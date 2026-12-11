"""Продолжение Этапа G4, раздел 10: сверка финансовых таблиц — сравнение
исходных (raw) значений с нормализованными числовыми, точные ссылки на
sheet/cell, явные статусы. НЕ вычисляет отсутствующие итоги моделью/LLM —
если строка "Итого" не найдена, статус not_applicable, а не "reconciled"
(раздел 10: "не утверждай, что это официальный итог документа").

Парсинг чисел — детерминированный (регулярные выражения + locale-агностичная
нормализация запятая/точка), не эвристика на базе LLM."""

import dataclasses
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.document import DocumentCell, DocumentTable, DocumentTableRow

_TOTAL_ROW_MARKERS = re.compile(r"итог|всего|итого|total|sum\b", re.IGNORECASE)
_NUMERIC_RE = re.compile(r"^-?[\d\s ]+([.,]\d+)?$")


def _parse_numeric(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip().replace(" ", "").replace(" ", "")
    if not cleaned:
        return None
    if not _NUMERIC_RE.match(raw.strip()):
        return None
    # Российский формат — запятая как десятичный разделитель, если есть
    # ровно одна запятая и нет точки; иначе считаем точку десятичным
    # разделителем (стандартный формат Excel/CSV).
    if "," in cleaned and "." not in cleaned:
        cleaned = cleaned.replace(",", ".")
    else:
        cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


@dataclasses.dataclass
class ColumnReconciliation:
    column_index: int
    source_rows: int
    parsed_rows: int
    sum_of_parsed_values: float
    declared_total: float | None
    status: str  # reconciled | reconciled_with_warnings | not_reconciled | not_applicable


@dataclasses.dataclass
class TableReconciliationReport:
    table_id: int
    sheet_name: str | None
    columns: list[ColumnReconciliation]


def reconcile_document_version(db: Session, document_version_id: int, *, tolerance: float = 0.01) -> list[TableReconciliationReport]:
    tables = db.execute(
        select(DocumentTable).where(DocumentTable.document_version_id == document_version_id)
    ).scalars().all()

    reports: list[TableReconciliationReport] = []
    for table in tables:
        rows = db.execute(
            select(DocumentTableRow).where(DocumentTableRow.table_id == table.id).order_by(DocumentTableRow.row_index)
        ).scalars().all()
        row_ids = [r.id for r in rows]
        if not row_ids:
            continue
        cells = db.execute(select(DocumentCell).where(DocumentCell.row_id.in_(row_ids))).scalars().all()
        cells_by_row: dict[int, list[DocumentCell]] = {}
        for c in cells:
            cells_by_row.setdefault(c.row_id, []).append(c)

        total_row_ids: set[int] = set()
        for row in rows:
            row_cells = cells_by_row.get(row.id, [])
            first_text = next((c.displayed_value or c.raw_value or "" for c in sorted(row_cells, key=lambda c: c.column_index)), "")
            if _TOTAL_ROW_MARKERS.search(first_text):
                total_row_ids.add(row.id)

        by_column: dict[int, list[tuple[int, float | None, bool]]] = {}
        for row in rows:
            if row.is_header:
                continue  # заголовок ("Статья"/"Сумма" и т.п.) не участвует в сверке чисел
            is_total_row = row.id in total_row_ids
            for cell in cells_by_row.get(row.id, []):
                value = _parse_numeric(cell.displayed_value or cell.raw_value)
                by_column.setdefault(cell.column_index, []).append((row.id, value, is_total_row))

        columns: list[ColumnReconciliation] = []
        for col_index, entries in sorted(by_column.items()):
            non_total = [(rid, v) for rid, v, is_total in entries if not is_total]
            total_entries = [v for _rid, v, is_total in entries if is_total and v is not None]
            numeric_non_total = [v for _rid, v in non_total if v is not None]
            source_rows = len(non_total)
            parsed_rows = len(numeric_non_total)
            if parsed_rows == 0:
                continue  # не числовая колонка — не участвует в сверке
            parsed_sum = sum(numeric_non_total)
            declared_total = total_entries[0] if total_entries else None

            if declared_total is None:
                status = "not_applicable"
            elif parsed_rows < source_rows:
                status = "reconciled_with_warnings"
            elif abs(parsed_sum - declared_total) <= tolerance:
                status = "reconciled"
            else:
                status = "not_reconciled"

            columns.append(
                ColumnReconciliation(
                    column_index=col_index,
                    source_rows=source_rows,
                    parsed_rows=parsed_rows,
                    sum_of_parsed_values=round(parsed_sum, 2),
                    declared_total=declared_total,
                    status=status,
                )
            )

        if columns:
            reports.append(
                TableReconciliationReport(table_id=table.id, sheet_name=table.sheet_name, columns=columns)
            )
    return reports

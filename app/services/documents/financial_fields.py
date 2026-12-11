"""Продолжение Этапа G4, раздел 9: канонические финансовые поля на уровне
document_cells (таблиц документов) — детерминированное распознавание
ЗАГОЛОВКОВ столбцов (regex, тот же словарь канонических имён, что и для
полей Pyrus-задач — app/services/field_mapping.py), БЕЗ LLM, без выдумывания
значений. Классифицирует столбец по заголовку, значения самих ячеек не
интерпретирует и не изменяет — только связывает column_index с
каноническим именем поля, если заголовок однозначно совпал с одним паттерном.

Это НЕ то же самое, что field_mapping.py (тот работает над определениями
полей Pyrus-формы через GET /forms/{id}, этот — над уже извлечёнными
табличными данными XLSX/CSV/legacy XLS)."""

import dataclasses

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.document import DocumentCell, DocumentTable, DocumentTableRow
from app.services.field_mapping import _PATTERNS


@dataclasses.dataclass
class ColumnFieldMapping:
    column_index: int
    header_text: str
    canonical_field: str


@dataclasses.dataclass
class TableFieldMappingReport:
    table_id: int
    sheet_name: str | None
    columns: list[ColumnFieldMapping]


def detect_financial_fields(db: Session, document_version_id: int) -> list[TableFieldMappingReport]:
    tables = db.execute(
        select(DocumentTable).where(DocumentTable.document_version_id == document_version_id)
    ).scalars().all()

    reports: list[TableFieldMappingReport] = []
    for table in tables:
        header_row = db.execute(
            select(DocumentTableRow)
            .where(DocumentTableRow.table_id == table.id, DocumentTableRow.is_header.is_(True))
            .limit(1)
        ).scalar_one_or_none()
        if header_row is None:
            continue
        header_cells = db.execute(
            select(DocumentCell).where(DocumentCell.row_id == header_row.id)
        ).scalars().all()

        columns: list[ColumnFieldMapping] = []
        for cell in header_cells:
            header_text = (cell.displayed_value or cell.raw_value or "").strip()
            if not header_text:
                continue
            for canonical, pattern, _allowed_types in _PATTERNS:
                if pattern.search(header_text):
                    columns.append(
                        ColumnFieldMapping(
                            column_index=cell.column_index,
                            header_text=header_text,
                            canonical_field=canonical,
                        )
                    )
                    break  # первое совпадение — не приписываем столбцу два канонических имени

        if columns:
            reports.append(
                TableFieldMappingReport(table_id=table.id, sheet_name=table.sheet_name, columns=columns)
            )
    return reports

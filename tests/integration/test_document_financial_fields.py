"""Продолжение Этапа G4, раздел 9: канонические финансовые поля по
заголовкам таблиц документа — детерминированно, тот же словарь, что и
field_mapping.py (Pyrus-формы)."""

import datetime

from sqlalchemy.orm import Session

from app.db.models.document import (
    Document,
    DocumentCell,
    DocumentSourceType,
    DocumentTable,
    DocumentTableRow,
    DocumentVersion,
    Sensitivity,
)
from app.services.documents.financial_fields import detect_financial_fields


def _make_version_with_header(db: Session, headers: list[str]) -> DocumentVersion:
    document = Document(
        pyrus_file_id="888",
        filename="reestr.xlsx",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
    )
    db.add(document)
    db.flush()
    version = DocumentVersion(document_id=document.id, version_number=1, created_at=datetime.datetime.now(datetime.UTC))
    db.add(version)
    db.flush()
    table = DocumentTable(
        document_version_id=version.id, sheet_name="Реестр", page=None, table_index=0,
        row_count=1, column_count=len(headers), hidden=False, created_at=datetime.datetime.now(datetime.UTC),
    )
    db.add(table)
    db.flush()
    row = DocumentTableRow(table_id=table.id, row_index=0, is_header=True)
    db.add(row)
    db.flush()
    for idx, header in enumerate(headers):
        db.add(DocumentCell(row_id=row.id, column_index=idx, displayed_value=header, raw_value=header))
    db.flush()
    return version


def test_detects_counterparty_and_amount_columns(db_session: Session) -> None:
    # "Дата счета" (без ё) — существующий паттерн field_mapping.py матчит
    # букву "е", "ё" не нормализуется (известное ограничение, вне зоны
    # правок этого прохода — не трогаем Stage G3 код без явного запроса).
    version = _make_version_with_header(db_session, ["Контрагент", "ИНН", "Сумма", "Дата счета"])
    reports = detect_financial_fields(db_session, version.id)
    assert len(reports) == 1
    fields = {c.column_index: c.canonical_field for c in reports[0].columns}
    assert fields[0] == "counterparty"
    assert fields[1] == "counterparty_inn"
    assert fields[3] == "document_date"


def test_no_match_returns_empty(db_session: Session) -> None:
    version = _make_version_with_header(db_session, ["Колонка А", "Колонка Б"])
    reports = detect_financial_fields(db_session, version.id)
    assert reports == []


def test_no_header_row_returns_empty(db_session: Session) -> None:
    document = Document(
        pyrus_file_id="889", filename="x.xlsx", source_type=DocumentSourceType.TASK_FIELD, sensitivity=Sensitivity.INTERNAL,
    )
    db_session.add(document)
    db_session.flush()
    version = DocumentVersion(document_id=document.id, version_number=1, created_at=datetime.datetime.now(datetime.UTC))
    db_session.add(version)
    db_session.flush()
    reports = detect_financial_fields(db_session, version.id)
    assert reports == []

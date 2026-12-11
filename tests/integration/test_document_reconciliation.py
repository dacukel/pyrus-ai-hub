"""Продолжение Этапа G4, раздел 10: сверка финансовых таблиц — реальные
статусы (reconciled/reconciled_with_warnings/not_reconciled/not_applicable),
без вычисления недостающих итогов."""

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
from app.services.documents.reconciliation import reconcile_document_version


def _make_version(db: Session) -> DocumentVersion:
    document = Document(
        pyrus_file_id="999",
        filename="smeta.xlsx",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
    )
    db.add(document)
    db.flush()
    version = DocumentVersion(document_id=document.id, version_number=1, created_at=datetime.datetime.now(datetime.UTC))
    db.add(version)
    db.flush()
    return version


def _add_table(db: Session, version_id: int, rows: list[list[str]]) -> DocumentTable:
    table = DocumentTable(
        document_version_id=version_id, sheet_name="Смета", page=None, table_index=0,
        row_count=len(rows), column_count=max(len(r) for r in rows), hidden=False,
        created_at=datetime.datetime.now(datetime.UTC),
    )
    db.add(table)
    db.flush()
    for row_idx, row in enumerate(rows):
        row_obj = DocumentTableRow(table_id=table.id, row_index=row_idx, is_header=(row_idx == 0))
        db.add(row_obj)
        db.flush()
        for col_idx, value in enumerate(row):
            db.add(DocumentCell(row_id=row_obj.id, column_index=col_idx, displayed_value=value, raw_value=value))
    db.flush()
    return table


def test_reconciled_when_total_matches_sum(db_session: Session) -> None:
    version = _make_version(db_session)
    _add_table(db_session, version.id, [
        ["Статья", "Сумма"],
        ["Аренда", "1000"],
        ["Связь", "200"],
        ["Итого", "1200"],
    ])
    reports = reconcile_document_version(db_session, version.id)
    assert len(reports) == 1
    amount_column = next(c for c in reports[0].columns if c.declared_total is not None)
    assert amount_column.status == "reconciled"
    assert amount_column.sum_of_parsed_values == 1200.0


def test_not_reconciled_when_total_mismatches(db_session: Session) -> None:
    version = _make_version(db_session)
    _add_table(db_session, version.id, [
        ["Статья", "Сумма"],
        ["Аренда", "1000"],
        ["Связь", "200"],
        ["Итого", "9999"],
    ])
    reports = reconcile_document_version(db_session, version.id)
    amount_column = next(c for c in reports[0].columns if c.declared_total is not None)
    assert amount_column.status == "not_reconciled"


def test_not_applicable_without_total_row(db_session: Session) -> None:
    version = _make_version(db_session)
    _add_table(db_session, version.id, [
        ["Статья", "Сумма"],
        ["Аренда", "1000"],
        ["Связь", "200"],
    ])
    reports = reconcile_document_version(db_session, version.id)
    amount_column = next(c for c in reports[0].columns)
    assert amount_column.status == "not_applicable"
    assert amount_column.declared_total is None


def test_reconciled_with_warnings_on_unparseable_cell(db_session: Session) -> None:
    version = _make_version(db_session)
    _add_table(db_session, version.id, [
        ["Статья", "Сумма"],
        ["Аренда", "1000"],
        ["Связь", "н/д"],
        ["Итого", "1000"],
    ])
    reports = reconcile_document_version(db_session, version.id)
    amount_column = next(c for c in reports[0].columns if c.declared_total is not None)
    assert amount_column.status == "reconciled_with_warnings"
    assert amount_column.parsed_rows < amount_column.source_rows


def test_russian_comma_decimal_parsed_correctly(db_session: Session) -> None:
    version = _make_version(db_session)
    _add_table(db_session, version.id, [
        ["Статья", "Сумма"],
        ["Аренда", "1000,50"],
        ["Итого", "1000,50"],
    ])
    reports = reconcile_document_version(db_session, version.id)
    amount_column = next(c for c in reports[0].columns if c.declared_total is not None)
    assert amount_column.status == "reconciled"
    assert amount_column.sum_of_parsed_values == 1000.5

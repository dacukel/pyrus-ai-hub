"""Этап G5-финал, раздел 9: controlled reconciliation — статусы
reconciled/reconciled_with_warnings/not_reconciled/not_applicable на
синтетических document_cells (изолировано от боевого объёма)."""

import datetime

from sqlalchemy.orm import Session

from app.db.enums import (
    DocumentExtractionStatus,
    DocumentPipelineStatus,
    DocumentSourceType,
    Sensitivity,
)
from app.db.models.canonical import FinancialTableMapping
from app.db.models.document import (
    Document,
    DocumentCell,
    DocumentTable,
    DocumentTableRow,
    DocumentVersion,
)
from app.services.canonical.financial_reconciliation import reconcile_financial_table_mapping


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_table_with_cells(db: Session, amount_values: list[str | None]) -> tuple[Document, int]:
    import uuid

    document = Document(
        pyrus_file_id=str(uuid.uuid4().int % 900_000_000 + 1_000_000_000), filename="test.xlsx",
        source_type=DocumentSourceType.TASK_FIELD, sensitivity=Sensitivity.INTERNAL,
        download_status=DocumentPipelineStatus.READY, extraction_status=DocumentExtractionStatus.DONE,
    )
    db.add(document)
    db.flush()
    version = DocumentVersion(document_id=document.id, version_number=1, created_at=_now())
    db.add(version)
    db.flush()
    table = DocumentTable(document_version_id=version.id, table_index=0, hidden=False, created_at=_now())
    db.add(table)
    db.flush()

    # header row (row_index=0) — исключается mapping.header_row
    header_row = DocumentTableRow(table_id=table.id, row_index=0)
    db.add(header_row)
    db.flush()
    db.add(DocumentCell(row_id=header_row.id, column_index=0, displayed_value="Сумма", is_merged=False))

    for i, value in enumerate(amount_values, start=1):
        row = DocumentTableRow(table_id=table.id, row_index=i)
        db.add(row)
        db.flush()
        db.add(DocumentCell(row_id=row.id, column_index=0, displayed_value=value, is_merged=False))
    db.flush()
    return document, table.id


def _make_mapping(db: Session, table_id: int, *, document_id: int) -> FinancialTableMapping:
    mapping = FinancialTableMapping(
        source_id=None, table_signature=f"test:sig:{table_id}", header_row=0,
        amount_column=0, review_status="verified", evidence={}, sample_table_ids=[table_id], table_count=1,
    )
    db.add(mapping)
    db.flush()
    return mapping


def test_reconciliation_fully_parseable_is_reconciled(db_session: Session) -> None:
    _doc, table_id = _make_table_with_cells(db_session, ["1000", "2000", "3000"])
    mapping = _make_mapping(db_session, table_id, document_id=_doc.id)

    result = reconcile_financial_table_mapping(db_session, mapping.id)
    assert result["reconciliation_status"] == "reconciled"
    assert result["source_rows"] == 3
    assert result["parsed_rows"] == 3
    assert result["invalid_numeric_cells"] == 0


def test_reconciliation_mostly_invalid_is_not_reconciled(db_session: Session) -> None:
    _doc, table_id = _make_table_with_cells(db_session, ["не число", "тоже не число", "1000"])
    mapping = _make_mapping(db_session, table_id, document_id=_doc.id)

    result = reconcile_financial_table_mapping(db_session, mapping.id)
    assert result["reconciliation_status"] == "not_reconciled"
    assert result["invalid_numeric_cells"] == 2


def test_reconciliation_partial_invalid_is_reconciled_with_warnings(db_session: Session) -> None:
    # 60% валидных (3 из 5) — между порогами 50% и 95% → reconciled_with_warnings
    _doc, table_id = _make_table_with_cells(db_session, ["1000", "2000", "3000", "плохо", "плохо2"])
    mapping = _make_mapping(db_session, table_id, document_id=_doc.id)

    result = reconcile_financial_table_mapping(db_session, mapping.id)
    assert result["reconciliation_status"] == "reconciled_with_warnings"


def test_reconciliation_empty_table_is_not_applicable(db_session: Session) -> None:
    _doc, table_id = _make_table_with_cells(db_session, [None, "", None])
    mapping = _make_mapping(db_session, table_id, document_id=_doc.id)

    result = reconcile_financial_table_mapping(db_session, mapping.id)
    assert result["reconciliation_status"] == "not_applicable"
    assert result["source_rows"] == 0


def test_reconciliation_skips_non_verified_mapping(db_session: Session) -> None:
    _doc, table_id = _make_table_with_cells(db_session, ["1000"])
    mapping = FinancialTableMapping(
        table_signature=f"test:sig:pending:{table_id}", review_status="pending_review",
        evidence={}, sample_table_ids=[table_id], table_count=1,
    )
    db_session.add(mapping)
    db_session.flush()

    result = reconcile_financial_table_mapping(db_session, mapping.id)
    assert result["reconciliation_status"] == "not_applicable"
    assert "pending_review" in result["reason"]


def test_reconciliation_uses_decimal_not_float(db_session: Session) -> None:
    """Раздел 11: суммы — Decimal, не float."""
    import decimal

    _doc, table_id = _make_table_with_cells(db_session, ["1000.10", "2000.20"])
    mapping = _make_mapping(db_session, table_id, document_id=_doc.id)

    result = reconcile_financial_table_mapping(db_session, mapping.id)
    assert isinstance(result["normalized_total"], decimal.Decimal)
    assert result["normalized_total"] == decimal.Decimal("3000.30")

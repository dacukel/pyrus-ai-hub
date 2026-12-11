"""Этап G4: extract/xlsx.py на синтетической книге (openpyxl) — проверяет
формулу/кэшированное значение/адрес/объединённые ячейки/скрытый лист."""

import io

import openpyxl

from app.services.documents.extract import xlsx as xlsx_extract
from app.services.documents.extract.errors import CorruptedDocumentError, EmptyDocumentError


def _build_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Смета"
    ws["A1"] = "Статья"
    ws["B1"] = "Сумма"
    ws["A2"] = "Аренда"
    ws["B2"] = 1000
    ws["A3"] = "Итого"
    ws["B3"] = "=B2*2"
    ws["B3"].number_format = "#,##0.00"
    ws.merge_cells("A1:A1")  # тривиальный merge для проверки флага
    ws.merge_cells("A4:B4")
    ws["A4"] = "Объединённая шапка"

    hidden = wb.create_sheet("Служебный")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "секрет"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_extract_xlsx_cells_and_formula() -> None:
    result = xlsx_extract.extract_xlsx(_build_xlsx())
    sheet = next(s for s in result.sheets if s.name == "Смета")
    b3 = next(c for c in sheet.cells if c.address == "B3")
    assert b3.formula == "=B2*2"
    assert b3.number_format == "#,##0.00"


def test_extract_xlsx_merged_cells() -> None:
    result = xlsx_extract.extract_xlsx(_build_xlsx())
    sheet = next(s for s in result.sheets if s.name == "Смета")
    a4 = next(c for c in sheet.cells if c.address == "A4")
    assert a4.is_merged is True
    assert "A4:B4" in sheet.merged_ranges


def test_extract_xlsx_hidden_sheet_flagged() -> None:
    result = xlsx_extract.extract_xlsx(_build_xlsx())
    hidden_sheet = next(s for s in result.sheets if s.name == "Служебный")
    assert hidden_sheet.hidden is True


def test_extract_xlsx_empty_raises() -> None:
    try:
        xlsx_extract.extract_xlsx(b"")
        raise AssertionError("должно было поднять EmptyDocumentError")
    except EmptyDocumentError:
        pass


def test_extract_xlsx_corrupted_raises() -> None:
    try:
        xlsx_extract.extract_xlsx(b"not an xlsx file, just garbage bytes 7000000001")
        raise AssertionError("должно было поднять CorruptedDocumentError")
    except CorruptedDocumentError:
        pass

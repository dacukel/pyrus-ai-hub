"""Продолжение Этапа G4: extract/xls.py на синтетической legacy-книге,
записанной xlwt (dev-зависимость только для тестовых фикстур)."""

import io

import xlwt

from app.services.documents.extract import xls as xls_extract
from app.services.documents.extract.errors import CorruptedDocumentError, EmptyDocumentError


def _build_xls() -> bytes:
    wb = xlwt.Workbook()
    ws = wb.add_sheet("Смета")
    ws.write(0, 0, "Статья")
    ws.write(0, 1, "Сумма")
    ws.write(1, 0, "Аренда")
    ws.write(1, 1, 1000)
    wb.add_sheet("Служебный").write(0, 0, "секрет")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_extract_xls_cells() -> None:
    result = xls_extract.extract_xls(_build_xls())
    sheet = next(s for s in result.sheets if s.name == "Смета")
    a2 = next(c for c in sheet.cells if c.address == "A2")
    assert a2.displayed_value == "Аренда"
    b2 = next(c for c in sheet.cells if c.address == "B2")
    assert b2.displayed_value == "1000.0"


def test_extract_xls_no_formula_support_documented() -> None:
    result = xls_extract.extract_xls(_build_xls())
    sheet = next(s for s in result.sheets if s.name == "Смета")
    assert all(getattr(c, "formula", None) is None for c in sheet.cells)


def test_extract_xls_empty_raises() -> None:
    try:
        xls_extract.extract_xls(b"")
        raise AssertionError("должно было поднять EmptyDocumentError")
    except EmptyDocumentError:
        pass


def test_extract_xls_corrupted_raises() -> None:
    try:
        xls_extract.extract_xls(b"not a real xls file at all, just garbage bytes 7000000001")
        raise AssertionError("должно было поднять CorruptedDocumentError")
    except CorruptedDocumentError:
        pass

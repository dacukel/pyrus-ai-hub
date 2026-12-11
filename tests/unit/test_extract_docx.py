"""Этап G4: extract/docx.py на синтетическом DOCX, построенном той же
библиотекой (python-docx) — без реальных корпоративных документов."""

import io

import docx

from app.services.documents.extract import docx as docx_extract
from app.services.documents.extract.errors import CorruptedDocumentError, EmptyDocumentError


def _build_docx() -> bytes:
    document = docx.Document()
    document.add_heading("Заголовок раздела", level=1)
    document.add_paragraph("Обычный параграф текста.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Контрагент"
    table.cell(0, 1).text = "ООО Ромашка"
    table.cell(1, 0).text = "Сумма"
    table.cell(1, 1).text = "1000"
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def test_extract_docx_paragraphs_and_headings() -> None:
    result = docx_extract.extract_docx(_build_docx())
    headings = [p for p in result.paragraphs if p.is_heading]
    assert len(headings) == 1
    assert headings[0].text == "Заголовок раздела"
    body = [p for p in result.paragraphs if not p.is_heading and p.text.strip()]
    assert any(p.text == "Обычный параграф текста." for p in body)


def test_extract_docx_table() -> None:
    result = docx_extract.extract_docx(_build_docx())
    assert len(result.tables) == 1
    rows = result.tables[0].rows
    assert rows[0] == ["Контрагент", "ООО Ромашка"]
    assert rows[1] == ["Сумма", "1000"]


def test_extract_docx_empty_raises() -> None:
    try:
        docx_extract.extract_docx(b"")
        raise AssertionError("должно было поднять EmptyDocumentError")
    except EmptyDocumentError:
        pass


def test_extract_docx_corrupted_raises() -> None:
    try:
        docx_extract.extract_docx(b"not a docx file, just garbage bytes 7000000001")
        raise AssertionError("должно было поднять CorruptedDocumentError")
    except CorruptedDocumentError:
        pass


def test_extract_docx_password_protected_ole_container_raises() -> None:
    from app.services.documents.extract.errors import PasswordProtectedError

    ole_magic_prefix = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 100
    try:
        docx_extract.extract_docx(ole_magic_prefix)
        raise AssertionError("должно было поднять PasswordProtectedError")
    except PasswordProtectedError:
        pass

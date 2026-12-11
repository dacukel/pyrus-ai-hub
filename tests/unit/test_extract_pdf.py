"""Этап G4: тесты extract/pdf.py на синтетических фикстурах (никаких
реальных корпоративных документов — построены в памяти)."""

import io

import pymupdf
import pypdf
from PIL import Image, ImageDraw

from app.services.documents.extract import pdf as pdf_extract
from app.services.documents.extract.errors import CorruptedDocumentError, EmptyDocumentError


def _build_minimal_pdf(text: str) -> bytes:
    """Собирает минимально валидный однострочный PDF с текстовым слоем,
    вычисляя реальные byte-offset'ы xref (иначе многие ридеры, включая
    pypdf в strict-режиме, могут отклонить файл)."""
    content_stream = f"BT /F1 24 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content_stream)).encode() + b" >>\nstream\n"
        + content_stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"

    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode()
    out += f"startxref\n{xref_offset}\n%%EOF".encode()
    return bytes(out)


def test_extract_pdf_reads_text_layer() -> None:
    pdf_bytes = _build_minimal_pdf("Test PDF text")
    result = pdf_extract.extract_pdf(pdf_bytes)
    assert result.page_count == 1
    assert result.pages[0].has_text_layer is True
    assert "Test PDF text" in result.pages[0].text
    assert result.needs_ocr is False


def test_extract_pdf_detects_missing_text_layer() -> None:
    pdf_bytes = _build_minimal_pdf("")
    result = pdf_extract.extract_pdf(pdf_bytes)
    assert result.pages[0].has_text_layer is False
    assert result.needs_ocr is True


def _build_scanned_pdf(text: str) -> bytes:
    """PDF из ОДНОГО растрового изображения без текстового слоя — симулирует
    отсканированный документ. Строится через PyMuPDF (та же библиотека, что
    рендерит страницы в pipeline) + PIL для текста на изображении."""
    image = Image.new("RGB", (600, 200), color="white")
    draw = ImageDraw.Draw(image)
    draw.text((10, 80), text, fill="black")
    img_buf = io.BytesIO()
    image.save(img_buf, format="PNG")

    doc = pymupdf.open()
    page = doc.new_page(width=600, height=200)
    page.insert_image(pymupdf.Rect(0, 0, 600, 200), stream=img_buf.getvalue())
    out = doc.tobytes()
    doc.close()
    return out


def test_extract_pdf_ocr_fallback_reads_scanned_page() -> None:
    pdf_bytes = _build_scanned_pdf("SCANNED TEXT")
    result = pdf_extract.extract_pdf(pdf_bytes, ocr_enabled=True)
    assert result.pages[0].has_text_layer is False
    assert result.ocr_pages_attempted == 1
    assert result.pages[0].ocr is not None
    assert "SCANNED" in result.pages[0].text.upper() or "TEXT" in result.pages[0].text.upper()
    assert result.needs_ocr is False  # OCR закрыл пробел


def test_extract_pdf_without_ocr_enabled_stays_needs_ocr() -> None:
    pdf_bytes = _build_scanned_pdf("SCANNED TEXT")
    result = pdf_extract.extract_pdf(pdf_bytes, ocr_enabled=False)
    assert result.ocr_pages_attempted == 0
    assert result.needs_ocr is True


def test_extract_pdf_password_protected_raises() -> None:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt(user_password="secret123")
    buf = io.BytesIO()
    writer.write(buf)

    try:
        pdf_extract.extract_pdf(buf.getvalue())
        raise AssertionError("должно было поднять PasswordProtectedError")
    except pdf_extract.PasswordProtectedError:
        pass


def test_extract_pdf_empty_raises() -> None:
    try:
        pdf_extract.extract_pdf(b"")
        raise AssertionError("должно было поднять EmptyDocumentError")
    except EmptyDocumentError:
        pass


def test_extract_pdf_corrupted_raises() -> None:
    try:
        pdf_extract.extract_pdf(b"this is not a PDF file at all, just plain garbage text data")
        raise AssertionError("должно было поднять CorruptedDocumentError")
    except CorruptedDocumentError:
        pass

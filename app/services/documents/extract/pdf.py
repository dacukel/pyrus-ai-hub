"""Этап G4, раздел 12/G4E: детерминированное извлечение из PDF — текстовый
слой постранично через pypdf; страницы БЕЗ текстового слоя рендерятся в
растр через PyMuPDF (pymupdf) и прогоняются через OCR (extract/ocr.py) —
только те страницы, где текстового слоя действительно нет/недостаточно, не
весь документ целиком (раздел 7 продолжения G4: "не OCR-ить весь документ
без необходимости").

PyMuPDF выбран вместо poppler-utils/pdf2image — самодостаточная библиотека
(бинарный movpdf уже внутри wheel), не требует системного пакета poppler в
Dockerfile, меньше риска для образа. Рендер работает только в памяти, не
пишет файлы на диск и не выполняет JavaScript/embedded actions документа
(PyMuPDF не исполняет PDF-скрипты при обычном рендере страницы)."""

import dataclasses
import io

import pymupdf
import pypdf

from app.services.documents.extract.errors import (
    CorruptedDocumentError,
    EmptyDocumentError,
    PasswordProtectedError,
)
from app.services.documents.extract.ocr import OcrResult, ocr_image

__all__ = [
    "MAX_OCR_PAGES",
    "CorruptedDocumentError",
    "EmptyDocumentError",
    "PasswordProtectedError",
    "PdfExtractionResult",
    "PdfPageResult",
    "extract_pdf",
    "render_page_to_png",
]

# Раздел 7 продолжения G4: явные пределы, чтобы один патологический PDF (сотни
# страниц, огромное DPI) не положил worker.
MAX_OCR_PAGES = 30
RENDER_DPI = 200
MAX_RENDER_DPI = 300


@dataclasses.dataclass
class PdfPageResult:
    page_number: int
    text: str
    has_text_layer: bool
    ocr: OcrResult | None = None


@dataclasses.dataclass
class PdfExtractionResult:
    pages: list[PdfPageResult]
    page_count: int
    needs_ocr: bool  # хотя бы одна страница без текстового слоя (после OCR-попытки)
    ocr_pages_attempted: int = 0
    ocr_pages_skipped_over_limit: int = 0


def _decrypt_if_needed(reader: pypdf.PdfReader) -> None:
    if not reader.is_encrypted:
        return
    try:
        if reader.decrypt("") == pypdf.PasswordType.NOT_DECRYPTED:
            raise PasswordProtectedError("PDF защищён паролем")
    except NotImplementedError as exc:
        raise PasswordProtectedError("PDF защищён паролем (неподдерживаемый алгоритм)") from exc


def render_page_to_png(data: bytes, page_number_zero_based: int, *, dpi: int = RENDER_DPI) -> bytes:
    """Рендерит ОДНУ страницу PDF в PNG (в памяти). page_number_zero_based —
    индекс страницы с 0, как в PyMuPDF."""
    dpi = min(dpi, MAX_RENDER_DPI)
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - любая ошибка открытия -> CorruptedDocumentError
        raise CorruptedDocumentError(f"PyMuPDF не смог открыть PDF: {exc}") from exc
    try:
        if doc.needs_pass:
            raise PasswordProtectedError("PDF защищён паролем (PyMuPDF)")
        page = doc.load_page(page_number_zero_based)
        zoom = dpi / 72.0
        matrix = pymupdf.Matrix(zoom, zoom)
        pixmap = page.get_pixmap(matrix=matrix, alpha=False)
        return pixmap.tobytes("png")
    finally:
        doc.close()


def extract_pdf(data: bytes, *, ocr_enabled: bool = False) -> PdfExtractionResult:
    if not data:
        raise EmptyDocumentError("PDF нулевого размера")
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        _decrypt_if_needed(reader)
        raw_pages = list(reader.pages)
    except PasswordProtectedError:
        raise
    except Exception as exc:  # noqa: BLE001 - повреждённый/нечитаемый PDF -> явный статус, не generic FAILED
        raise CorruptedDocumentError(f"pypdf не смог прочитать PDF: {exc}") from exc

    pages: list[PdfPageResult] = []
    for i, page in enumerate(raw_pages, start=1):
        text = page.extract_text() or ""
        pages.append(PdfPageResult(page_number=i, text=text, has_text_layer=bool(text.strip())))

    ocr_attempted = 0
    ocr_skipped = 0
    if ocr_enabled:
        for p in pages:
            if p.has_text_layer:
                continue
            if ocr_attempted >= MAX_OCR_PAGES:
                ocr_skipped += 1
                continue
            try:
                png_bytes = render_page_to_png(data, p.page_number - 1)
                p.ocr = ocr_image(png_bytes)
                p.text = p.ocr.text
                ocr_attempted += 1
            except (CorruptedDocumentError, PasswordProtectedError):
                raise
            except Exception:  # noqa: BLE001 - раздел 8: ошибка OCR одной страницы не должна ронять весь документ
                ocr_skipped += 1

    return PdfExtractionResult(
        pages=pages,
        page_count=len(pages),
        needs_ocr=any(not p.has_text_layer and p.ocr is None for p in pages),
        ocr_pages_attempted=ocr_attempted,
        ocr_pages_skipped_over_limit=ocr_skipped,
    )

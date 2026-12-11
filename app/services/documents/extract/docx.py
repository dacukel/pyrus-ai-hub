"""Этап G4, раздел 12: детерминированное извлечение из DOCX — параграфы,
заголовки (по стилю Heading N), таблицы, колонтитулы, в порядке документа.

Комментарии DOCX НЕ извлекаются в этой версии — python-docx не имеет
нативной поддержки word/comments.xml (потребовался бы отдельный XML-парсинг
через python-docx internals); честно отмечено как пробел, а не выдумано.
"""

import dataclasses
import io

import docx

from app.services.documents.extract.errors import (
    CorruptedDocumentError,
    EmptyDocumentError,
    PasswordProtectedError,
    is_ole_compound_document,
)


@dataclasses.dataclass
class DocxParagraph:
    index: int
    text: str
    style: str | None
    is_heading: bool


@dataclasses.dataclass
class DocxTable:
    index: int
    rows: list[list[str]]


@dataclasses.dataclass
class DocxExtractionResult:
    paragraphs: list[DocxParagraph]
    tables: list[DocxTable]
    headers: list[str]
    footers: list[str]


def extract_docx(data: bytes) -> DocxExtractionResult:
    if not data:
        raise EmptyDocumentError("DOCX нулевого размера")
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - классифицируем ниже по сигнатуре файла
        if is_ole_compound_document(data):
            raise PasswordProtectedError("DOCX защищён паролем (OLE-контейнер)") from exc
        raise CorruptedDocumentError(f"python-docx не смог прочитать DOCX: {exc}") from exc

    paragraphs: list[DocxParagraph] = []
    for i, p in enumerate(document.paragraphs):
        style_name = p.style.name if p.style is not None else None
        is_heading = bool(style_name and style_name.lower().startswith("heading"))
        paragraphs.append(DocxParagraph(index=i, text=p.text, style=style_name, is_heading=is_heading))

    tables: list[DocxTable] = []
    for ti, t in enumerate(document.tables):
        rows = [[cell.text for cell in row.cells] for row in t.rows]
        tables.append(DocxTable(index=ti, rows=rows))

    headers: list[str] = []
    footers: list[str] = []
    for section in document.sections:
        header_text = "\n".join(p.text for p in section.header.paragraphs if p.text.strip())
        if header_text:
            headers.append(header_text)
        footer_text = "\n".join(p.text for p in section.footer.paragraphs if p.text.strip())
        if footer_text:
            footers.append(footer_text)

    return DocxExtractionResult(paragraphs=paragraphs, tables=tables, headers=headers, footers=footers)

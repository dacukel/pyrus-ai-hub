"""Этап G4, раздел 12: детерминированное извлечение из PPTX — слайды,
текстовые блоки, таблицы, заметки докладчика, номер слайда."""

import dataclasses
import io

from pptx import Presentation


@dataclasses.dataclass
class PptxSlide:
    index: int
    text_boxes: list[str]
    tables: list[list[list[str]]]
    notes: str | None


@dataclasses.dataclass
class PptxExtractionResult:
    slides: list[PptxSlide]


def extract_pptx(data: bytes) -> PptxExtractionResult:
    presentation = Presentation(io.BytesIO(data))
    slides: list[PptxSlide] = []
    for i, slide in enumerate(presentation.slides, start=1):
        text_boxes: list[str] = []
        tables: list[list[list[str]]] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                text = "\n".join(p.text for p in shape.text_frame.paragraphs)
                if text.strip():
                    text_boxes.append(text)
            if shape.has_table:
                rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
                tables.append(rows)
        notes = None
        if slide.has_notes_slide:
            notes_frame = slide.notes_slide.notes_text_frame
            if notes_frame is not None and notes_frame.text.strip():
                notes = notes_frame.text
        slides.append(PptxSlide(index=i, text_boxes=text_boxes, tables=tables, notes=notes))
    return PptxExtractionResult(slides=slides)

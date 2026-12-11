"""Этап G4: extract/pptx.py на синтетической презентации (python-pptx)."""

import io

from pptx import Presentation
from pptx.util import Inches

from app.services.documents.extract import pptx as pptx_extract


def _build_pptx() -> bytes:
    presentation = Presentation()
    slide_layout = presentation.slide_layouts[1]
    slide = presentation.slides.add_slide(slide_layout)
    slide.shapes.title.text = "Заголовок слайда"
    body = slide.placeholders[1]
    body.text_frame.text = "Текст содержимого"
    slide.notes_slide.notes_text_frame.text = "Заметка докладчика"

    table_shape = slide.shapes.add_table(2, 2, Inches(1), Inches(3), Inches(3), Inches(1))
    table = table_shape.table
    table.cell(0, 0).text = "Показатель"
    table.cell(0, 1).text = "Значение"

    buf = io.BytesIO()
    presentation.save(buf)
    return buf.getvalue()


def test_extract_pptx_text_and_notes() -> None:
    result = pptx_extract.extract_pptx(_build_pptx())
    assert len(result.slides) == 1
    slide = result.slides[0]
    assert any("Заголовок слайда" in t for t in slide.text_boxes)
    assert slide.notes == "Заметка докладчика"


def test_extract_pptx_table() -> None:
    result = pptx_extract.extract_pptx(_build_pptx())
    slide = result.slides[0]
    assert len(slide.tables) == 1
    assert slide.tables[0][0] == ["Показатель", "Значение"]

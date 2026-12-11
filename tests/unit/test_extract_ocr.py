"""Этап G4, раздел 13: живой локальный тест OCR (tesseract rus+eng,
установлен в Dockerfile) на синтетическом изображении, сгенерированном PIL —
без реальных корпоративных документов. Подтверждает, что OCR-конвейер
реально работает end-to-end на этой VM, а не только импортируется."""

import io

import pytest
from PIL import Image, ImageDraw

from app.services.documents.extract import ocr as ocr_extract


def _build_text_image(text: str) -> bytes:
    image = Image.new("RGB", (400, 100), color="white")
    draw = ImageDraw.Draw(image)
    draw.text((10, 30), text, fill="black")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def test_ocr_image_extracts_recognizable_text() -> None:
    image_bytes = _build_text_image("HELLO WORLD")
    result = ocr_extract.ocr_image(image_bytes, language="eng")
    assert result.engine == "tesseract"
    assert result.language == "eng"
    # Растровый шрифт по умолчанию у PIL низкого разрешения — не требуем
    # точного совпадения, только что OCR распознал хоть что-то осмысленное.
    assert "HELLO" in result.text.upper() or "WORLD" in result.text.upper()


def test_ocr_image_reports_confidence() -> None:
    image_bytes = _build_text_image("TEST")
    result = ocr_extract.ocr_image(image_bytes, language="eng")
    if result.text.strip():
        assert result.confidence is not None
        assert 0.0 <= result.confidence <= 1.0


def test_ocr_image_raises_ocr_timeout_error_on_timeout() -> None:
    """GATE D: живой инцидент — tesseract завис на 8+ минут при 99% CPU на
    реальном production-файле, держа открытой транзакцию БД и блокируя всю
    последующую волну backlog (следующие вызовы конкурировали за тот же
    CPU и тоже выглядели зависшими). Проверяет реальный timeout на
    настоящем tesseract-подпроцессе (timeout=0.001с гарантированно
    истекает раньше, чем tesseract успевает завершиться на любом
    изображении), не мок."""
    image_bytes = _build_text_image("TIMEOUT TEST")
    with pytest.raises(ocr_extract.OcrTimeoutError):
        ocr_extract.ocr_image(image_bytes, language="eng", timeout=0.001)

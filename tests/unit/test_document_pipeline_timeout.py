"""GATE D: worker isolation, раздел "per-stage timeouts" — тот же класс
живого инцидента, что и зависший tesseract (см.
tests/unit/test_extract_ocr.py), но для ЛЮБОЙ стадии _extract_and_persist
(pdf/docx/xlsx/xls/pptx-парсеры — чистый Python, без встроенного timeout).
Проверяет реальный SIGALRM-таймаут на настоящем time.sleep(), не мок."""

import time

import pytest

from app.services.documents.pipeline import ExtractionStageTimeoutError, _stage_timeout


def test_stage_timeout_raises_on_real_hang() -> None:
    with pytest.raises(ExtractionStageTimeoutError), _stage_timeout(1):
        time.sleep(5)


def test_stage_timeout_does_not_raise_when_fast_enough() -> None:
    with _stage_timeout(5):
        time.sleep(0.01)


def test_stage_timeout_zero_disables_timeout() -> None:
    # seconds<=0 — явно выключенный таймаут (напр. для отладки), не 0-секундный.
    with _stage_timeout(0):
        time.sleep(0.05)


def test_stage_timeout_cancels_alarm_after_normal_completion() -> None:
    """Живой риск, специфичный для signal.alarm (процесс-widе): если alarm
    не отменяется в finally, он может сработать ПОЗЖЕ, во время СЛЕДУЮЩЕЙ,
    не связанной операции — проверяет, что после успешного выхода из
    контекста повторный долгий sleep() уже не прерывается старым alarm."""
    with _stage_timeout(1):
        time.sleep(0.01)
    time.sleep(1.5)  # не должно поднять ExtractionStageTimeoutError

"""Этап G4, раздел 13: OCR — ТОЛЬКО когда текстовый слой отсутствует или
недостаточен, только локально (tesseract-ocr, rus+eng, установлен в
Dockerfile), никаких внешних API. Работает над отдельными изображениями
(PNG/JPEG/TIFF).

PDF-страницы без текстового слоя (см. extract/pdf.py::PdfExtractionResult.
needs_ocr) НЕ растеризуются и не прогоняются через OCR в этой версии — нет
poppler-utils/pdf2image в зависимостях (честный пробел, зафиксирован в
финальном отчёте Этапа G4, не имитируется).

Низкая уверенность OCR НЕ считается надёжным фактом (раздел 13: "low-
confidence OCR не трактуется как точный финансовый факт") — вызывающий код
обязан учитывать OcrResult.confidence при решении, использовать ли текст.
"""

import dataclasses
import io

import pytesseract
from PIL import Image

_ENGINE = "tesseract"


@dataclasses.dataclass
class OcrResult:
    text: str
    confidence: float | None
    engine: str
    engine_version: str
    language: str


def _engine_version() -> str:
    try:
        return str(pytesseract.get_tesseract_version())
    except Exception:  # noqa: BLE001 - версия не критична для результата OCR
        return "unknown"


class OcrTimeoutError(Exception):
    """GATE D: живой найденный инцидент — tesseract на одном (не выявленном
    заранее) изображении завис на 8+ минут при 99% CPU, держа открытой
    транзакцию БД (document_extractions в IN_PROGRESS) и блокируя всю
    остальную волну backlog (следующие вызовы конкурировали за тот же CPU
    и тоже казались "зависшими"). pytesseract.image_to_data без timeout
    ждёт tesseract-подпроцесс бесконечно. OCR_TIMEOUT_SECONDS — жёсткая
    граница; таймаут — честный, не-баговый терминальный исход (как
    UNSUPPORTED_FORMAT), не "зависание", а конкретная зафиксированная
    причина."""


_OCR_TIMEOUT_SECONDS = 60


def ocr_image(data: bytes, *, language: str = "rus+eng", timeout: float = _OCR_TIMEOUT_SECONDS) -> OcrResult:
    image = Image.open(io.BytesIO(data))
    try:
        result = pytesseract.image_to_data(
            image, lang=language, output_type=pytesseract.Output.DICT, timeout=timeout
        )
    except RuntimeError as exc:
        # pytesseract поднимает RuntimeError при истечении timeout (убивает
        # подпроцесс tesseract сам, не оставляя его орфаном — раньше внешний
        # kill -9 родительского процесса НЕ убивал tesseract, т.к. тот
        # регистрировался под родительским uvicorn, а не под CLI-процессом).
        raise OcrTimeoutError(f"tesseract не завершился за {timeout}с") from exc
    words: list[str] = []
    confidences: list[float] = []
    for word, conf in zip(result.get("text", []), result.get("conf", []), strict=False):
        if not word.strip():
            continue
        words.append(word)
        try:
            conf_value = float(conf)
        except (TypeError, ValueError):
            continue
        if conf_value >= 0:
            confidences.append(conf_value)
    avg_confidence = (sum(confidences) / len(confidences) / 100.0) if confidences else None
    return OcrResult(
        text=" ".join(words),
        confidence=avg_confidence,
        engine=_ENGINE,
        engine_version=_engine_version(),
        language=language,
    )

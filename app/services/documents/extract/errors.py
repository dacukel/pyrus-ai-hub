"""Продолжение Этапа G4, раздел 11: общие исключения извлечения — единые для
всех форматов (pdf/docx/xlsx/xls/pptx), чтобы pipeline.py ловил их один раз."""


class PasswordProtectedError(Exception):
    """Документ защищён паролем — легитимная внешняя блокировка (раздел 33
    исходного мастер-промпта Этапа G4), не баг."""


class CorruptedDocumentError(Exception):
    """Файл не парсится соответствующей библиотекой — повреждён/невалиден."""


class EmptyDocumentError(Exception):
    """Файл нулевого размера или без какого-либо извлекаемого содержимого."""


_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def is_ole_compound_document(data: bytes) -> bool:
    """OLE Compound File magic bytes — формат, в котором MS Office хранит
    зашифрованные паролем .docx/.xlsx/.pptx (обычный OOXML — это ZIP, а
    зашифрованный вариант — OLE-контейнер вокруг зашифрованного ZIP).
    Используется, чтобы отличить "запаролен" от "просто повреждён"."""
    return data[:8] == _OLE_MAGIC

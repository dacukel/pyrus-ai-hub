"""Этап G4, раздел 12: TXT/CSV/RTF/HTML — определение кодировки, нормализация,
удаление активного контента (script/style в HTML — раздел 12: "active-content
removal"). RTF — упрощённый детерминированный стриппер control words (в
зависимостях нет специализированной RTF-библиотеки); это best-effort
извлечение текста, не полная структурная модель RTF — честно отмечено, не
выдаётся как надёжный табличный/структурный источник.
"""

import csv
import html.parser
import io
import re

_ENCODINGS_TO_TRY = ("utf-8", "utf-8-sig", "cp1251", "latin-1")
_RTF_CONTROL_RE = re.compile(r"\\'[0-9a-fA-F]{2}|\\[a-zA-Z]+-?\d* ?|[{}]|\\\r?\n")


def detect_encoding(data: bytes) -> str:
    for enc in _ENCODINGS_TO_TRY:
        try:
            data.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "utf-8"


def extract_text_plain(data: bytes) -> str:
    enc = detect_encoding(data)
    return data.decode(enc, errors="replace")


def extract_csv_rows(data: bytes) -> list[list[str]]:
    enc = detect_encoding(data)
    text = data.decode(enc, errors="replace")
    return list(csv.reader(io.StringIO(text)))


class _HtmlTextExtractor(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:  # noqa: ARG002
        if tag in ("script", "style"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return " ".join(p.strip() for p in self._parts if p.strip())


def extract_html_text(data: bytes) -> str:
    enc = detect_encoding(data)
    text = data.decode(enc, errors="replace")
    parser = _HtmlTextExtractor()
    parser.feed(text)
    return parser.text()


def extract_rtf_text(data: bytes) -> str:
    enc = detect_encoding(data)
    text = data.decode(enc, errors="replace")
    return re.sub(r"\s+", " ", _RTF_CONTROL_RE.sub(" ", text)).strip()

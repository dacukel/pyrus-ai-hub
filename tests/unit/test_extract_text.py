"""Этап G4: extract/text.py — TXT/CSV/RTF/HTML на синтетических данных."""

from app.services.documents.extract import text as text_extract


def test_detect_encoding_utf8() -> None:
    data = "Привет, мир".encode()
    assert text_extract.detect_encoding(data) == "utf-8"


def test_detect_encoding_cp1251() -> None:
    data = "Привет, мир".encode("cp1251")
    assert text_extract.detect_encoding(data) == "cp1251"


def test_extract_text_plain() -> None:
    assert text_extract.extract_text_plain("простой текст".encode()) == "простой текст"


def test_extract_csv_rows_with_cyrillic() -> None:
    data = "Статья,Сумма\nАренда,1000\n".encode()
    rows = text_extract.extract_csv_rows(data)
    assert rows == [["Статья", "Сумма"], ["Аренда", "1000"]]


def test_extract_html_text_strips_script_and_style() -> None:
    html_doc = (
        "<html><head><style>body{color:red}</style></head>"
        "<body><script>alert(1)</script><p>Видимый текст</p></body></html>"
    ).encode()
    text = text_extract.extract_html_text(html_doc)
    assert "alert" not in text
    assert "color:red" not in text
    assert "Видимый текст" in text


def test_extract_rtf_text_strips_control_words() -> None:
    rtf = rb"{\rtf1\ansi\deff0 {\fonttbl{\f0 Arial;}}\f0 Hello World}"
    text = text_extract.extract_rtf_text(rtf)
    assert "Hello World" in text
    assert "\\rtf1" not in text

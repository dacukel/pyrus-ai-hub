"""Этап G4A, раздел 29: обнаружение файлов в field/comment — по реальной
структуре Pyrus (подтверждено https://pyrus.com/en/help/api/fields и
живым тестом 2026-08-23: {id, name, size, md5, version, root_id})."""

from app.services.documents.inventory import (
    declared_mime_from_filename,
    discover_files_in_task_payload,
    has_suspicious_extension,
)

_REAL_SHAPED_TASK = {
    "fields": [
        {
            "id": 5,
            "type": "file",
            "name": "Скан-копия счета",
            "value": [
                {
                    "id": 7000000001, "name": "Счет на оплату № 33.pdf", "size": 110854,
                    "version": 1, "md5": "D45F7000000001B6DAD23D6BE5BC3D",
                    "url": "https://pyrus.com/services/attachment?id=7000000001",
                }
            ],
        },
        {"id": 6, "type": "text", "name": "Комментарий"},
        {
            "id": 7,
            "type": "form_link",
            "name": "Договор",
            "info": {
                "fields": [
                    {
                        "id": 71, "type": "file", "name": "Приложение",
                        "value": [{"id": 999, "name": "appendix.docx", "size": 5000, "md5": "abc"}],
                    }
                ]
            },
        },
    ],
    "comments": [
        {"id": 1, "text": "просто текст"},
        {
            "id": 2, "text": "с файлом",
            "attachments": [{"id": 555, "name": "screenshot.png", "size": 2048}],
        },
    ],
}


def test_discovers_file_in_top_level_field() -> None:
    files = discover_files_in_task_payload(_REAL_SHAPED_TASK)
    by_id = {f.pyrus_file_id: f for f in files}
    assert 7000000001 in by_id
    f = by_id[7000000001]
    assert f.filename == "Счет на оплату № 33.pdf"
    assert f.size_bytes == 110854
    assert f.md5 == "D45F7000000001B6DAD23D6BE5BC3D"
    assert f.location == "field"
    assert f.field_id == 5


def test_discovers_file_in_nested_form_link_field() -> None:
    files = discover_files_in_task_payload(_REAL_SHAPED_TASK)
    by_id = {f.pyrus_file_id: f for f in files}
    assert 999 in by_id
    assert by_id[999].filename == "appendix.docx"


def test_discovers_file_in_comment_attachment() -> None:
    files = discover_files_in_task_payload(_REAL_SHAPED_TASK)
    by_id = {f.pyrus_file_id: f for f in files}
    assert 555 in by_id
    assert by_id[555].location == "comment"
    assert by_id[555].comment_id == 2


def test_text_field_produces_no_file() -> None:
    files = discover_files_in_task_payload(_REAL_SHAPED_TASK)
    assert len(files) == 3  # ровно 3 реальных файла в образце, не больше


def test_comment_without_attachments_is_ignored() -> None:
    files = discover_files_in_task_payload({"comments": [{"id": 1, "text": "x"}]})
    assert files == []


def test_empty_payload_produces_no_files() -> None:
    assert discover_files_in_task_payload({}) == []


def test_declared_mime_from_extension() -> None:
    assert declared_mime_from_filename("report.pdf") == "application/pdf"
    assert declared_mime_from_filename("data.xlsx") is not None
    assert declared_mime_from_filename(None) is None
    assert declared_mime_from_filename("no_extension") is None


def test_suspicious_extension_detection() -> None:
    assert has_suspicious_extension("invoice.exe") is True
    assert has_suspicious_extension("script.ps1") is True
    assert has_suspicious_extension("report.pdf") is False
    assert has_suspicious_extension(None) is False

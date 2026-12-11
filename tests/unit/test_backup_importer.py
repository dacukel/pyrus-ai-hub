"""Этап G3, раздел G3B-13/19: обнаружение backup-файлов без парсинга
содержимого (реальный формат не подтверждён образцом)."""

import zipfile

import pytest

from app.services.backup_importer import (
    UnsupportedBackupFormatError,
    discover_backup_files,
    parse_backup_file,
)


def test_missing_directory_reports_not_exists(tmp_path) -> None:
    report = discover_backup_files(tmp_path / "does_not_exist")
    assert report.dir_exists is False
    assert report.files == []


def test_empty_directory_reports_no_files(tmp_path) -> None:
    report = discover_backup_files(tmp_path)
    assert report.dir_exists is True
    assert report.files == []


def test_detects_valid_zip_archive(tmp_path) -> None:
    zip_path = tmp_path / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("dummy.txt", "content")

    report = discover_backup_files(tmp_path)
    assert len(report.files) == 1
    assert report.files[0].detected_kind == "zip_archive"
    assert report.files[0].is_valid_zip is True


def test_detects_corrupt_zip_as_invalid(tmp_path) -> None:
    zip_path = tmp_path / "corrupt.zip"
    zip_path.write_bytes(b"not a real zip file")

    report = discover_backup_files(tmp_path)
    assert report.files[0].detected_kind == "zip_archive"
    assert report.files[0].is_valid_zip is False


def test_detects_known_data_file_extensions(tmp_path) -> None:
    (tmp_path / "export.json").write_text("{}")
    (tmp_path / "export.csv").write_text("a,b")

    report = discover_backup_files(tmp_path)
    kinds = {f.path: f.detected_kind for f in report.files}
    assert kinds["export.json"] == "data_file"
    assert kinds["export.csv"] == "data_file"


def test_unknown_extension_is_reported_as_unknown(tmp_path) -> None:
    (tmp_path / "mystery.bin").write_bytes(b"\x00\x01")

    report = discover_backup_files(tmp_path)
    assert report.files[0].detected_kind == "unknown"


def test_parse_backup_file_always_raises_unsupported() -> None:
    # Раздел G3B-13: "не придумывай parser без реального backup sample" —
    # это должно оставаться true независимо от типа файла, пока не появится
    # реальный образец.
    import pathlib

    with pytest.raises(UnsupportedBackupFormatError):
        parse_backup_file(pathlib.Path("anything.zip"))


def test_subdirectories_are_ignored(tmp_path) -> None:
    (tmp_path / "subdir").mkdir()
    (tmp_path / "real_file.json").write_text("{}")

    report = discover_backup_files(tmp_path)
    assert len(report.files) == 1
    assert report.files[0].path == "real_file.json"

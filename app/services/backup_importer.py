"""Этап G3, раздел G3B-13: подготовительный контур Pyrus Sync Backup importer.

До получения реального файла backup от владельца парсер формата НЕ
реализуется (раздел G3B-13: "не придумывай parser без реального backup
sample"). Этот модуль ограничен тем, что можно сделать без знания реального
формата: обнаружение файлов в защищённом каталоге, определение типа файла
по расширению/сигнатуре (не по содержимому — содержимое неизвестного
формата не парсится), отчёт о готовности.
"""

import dataclasses
import pathlib
import zipfile

_KNOWN_ARCHIVE_SUFFIXES = {".zip"}
_KNOWN_DATA_SUFFIXES = {".json", ".csv", ".xlsx", ".xml"}


@dataclasses.dataclass
class DiscoveredBackupFile:
    path: str
    size_bytes: int
    detected_kind: str  # "zip_archive" | "data_file" | "unknown"
    is_valid_zip: bool | None  # None если не .zip


@dataclasses.dataclass
class BackupDiscoveryReport:
    import_dir: str
    dir_exists: bool
    files: list[DiscoveredBackupFile]


def discover_backup_files(import_dir: pathlib.Path) -> BackupDiscoveryReport:
    """Read-only: только перечисление и определение типа файла, без
    попытки разобрать содержимое (реальный формат Pyrus Sync Backup не
    подтверждён — раздел G3B-13)."""
    if not import_dir.is_dir():
        return BackupDiscoveryReport(import_dir=str(import_dir), dir_exists=False, files=[])

    files: list[DiscoveredBackupFile] = []
    for entry in sorted(import_dir.iterdir()):
        if not entry.is_file():
            continue
        suffix = entry.suffix.lower()
        if suffix in _KNOWN_ARCHIVE_SUFFIXES:
            kind = "zip_archive"
            is_valid_zip = zipfile.is_zipfile(entry)
        elif suffix in _KNOWN_DATA_SUFFIXES:
            kind = "data_file"
            is_valid_zip = None
        else:
            kind = "unknown"
            is_valid_zip = None
        files.append(
            DiscoveredBackupFile(
                path=entry.name, size_bytes=entry.stat().st_size,
                detected_kind=kind, is_valid_zip=is_valid_zip,
            )
        )
    return BackupDiscoveryReport(import_dir=str(import_dir), dir_exists=True, files=files)


class UnsupportedBackupFormatError(Exception):
    """Раздел G3B-13: формат Pyrus Sync Backup не подтверждён реальным
    образцом — импорт содержимого невозможен, пока владелец не предоставит
    реальный файл. Обнаружение файла (discover_backup_files) не требует
    этого — ошибка относится только к попытке РАЗОБРАТЬ содержимое."""


def parse_backup_file(path: pathlib.Path) -> None:
    raise UnsupportedBackupFormatError(
        f"Парсер формата Pyrus Sync Backup не реализован — раздел G3B-13 "
        f"прямо запрещает придумывать формат без реального образца. "
        f"Файл {path.name} обнаружен, но не может быть разобран. "
        f"Сначала подтвердите формат выгрузки для вашей версии Pyrus."
    )

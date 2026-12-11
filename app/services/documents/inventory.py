"""Этап G4A: metadata-only инвентаризация вложений Pyrus.

Не скачивает содержимое файлов — только метаданные, уже присутствующие в
JSON задачи (поле типа "file": {id, name, size, md5, version, root_id} —
подтверждено официальной документацией https://pyrus.com/en/help/api/fields
и живым тестом на реальном аккаунте, 2026-08-23). Использует уже
синхронизированные данные (normalized_payload для internal-источников,
расшифровку encrypted_raw_payload для confidential+) — новых обращений к
Pyrus API для самого сканирования не требуется.

MIME type НЕ является полем, которое отдаёт Pyrus для вложений (не
подтверждено документацией) — "declared MIME" здесь получается только из
расширения имени файла; "detected MIME" появится после реального скачивания
(G4B+) через определение по содержимому (magic bytes).
"""

import dataclasses
import mimetypes
from typing import Any

_KNOWN_SUSPICIOUS_EXTENSIONS = frozenset(
    {".exe", ".bat", ".cmd", ".sh", ".ps1", ".vbs", ".js", ".jar", ".scr", ".msi"}
)

# Раздел G4/12: системный реестр mimetypes не всегда знает современные
# Office Open XML форматы (найдено тестом: .xlsx давал None) — регистрируем
# явно для всех форматов из требуемого минимального списка (раздел 12).
_EXPLICIT_MIME_TYPES: dict[str, str] = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xls": "application/vnd.ms-excel",
    ".rtf": "application/rtf",
    ".csv": "text/csv",
}
for _ext, _mime in _EXPLICIT_MIME_TYPES.items():
    mimetypes.add_type(_mime, _ext)


@dataclasses.dataclass
class DiscoveredFile:
    pyrus_file_id: int
    filename: str | None
    size_bytes: int | None
    md5: str | None
    pyrus_version: int | None
    # "field"        — текущее значение поля формы
    # "comment"      — вложение комментария
    # "field_update" — значение поля в МОМЕНТ ИЗМЕНЕНИЯ: именно здесь
    #                  лежат прежние версии заменённых файлов
    location: str
    field_id: int | None = None
    field_name: str | None = None
    comment_id: int | None = None
    # root_id указывает на первую версию цепочки. У первой версии его нет.
    root_id: int | None = None


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _walk_fields_for_files(
    fields: list, *, location: str = "field", comment_id: int | None = None
) -> list[DiscoveredFile]:
    found: list[DiscoveredFile] = []
    for f in fields or []:
        if not isinstance(f, dict):
            continue
        if f.get("type") == "file":
            value = f.get("value")
            items = value if isinstance(value, list) else ([value] if value else [])
            for item in items:
                if isinstance(item, dict) and item.get("id"):
                    found.append(
                        DiscoveredFile(
                            pyrus_file_id=int(item["id"]), filename=item.get("name"),
                            size_bytes=item.get("size"), md5=item.get("md5"),
                            pyrus_version=item.get("version"), location=location,
                            field_id=f.get("id"), field_name=f.get("name"),
                            root_id=_as_int(item.get("root_id")),
                            comment_id=comment_id,
                        )
                    )
        info = f.get("info")
        children = info.get("fields") if isinstance(info, dict) else None
        if isinstance(children, list):
            found.extend(
                _walk_fields_for_files(children, location=location, comment_id=comment_id)
            )
    return found


def _extract_comment_files(comments: list) -> list[DiscoveredFile]:
    found: list[DiscoveredFile] = []
    for c in comments or []:
        if not isinstance(c, dict):
            continue
        attachments = c.get("attachments")
        if not attachments:
            continue
        for item in attachments:
            if not isinstance(item, dict):
                continue
            file_id = item.get("id") or item.get("attachment_id")
            if not file_id:
                continue
            found.append(
                DiscoveredFile(
                    pyrus_file_id=int(file_id), filename=item.get("name"),
                    size_bytes=item.get("size"), md5=item.get("md5"),
                    pyrus_version=item.get("version"), location="comment",
                    comment_id=_as_int(c.get("id")),
                    root_id=_as_int(item.get("root_id")),
                )
            )
    return found


def _extract_field_update_files(comments: list) -> list[DiscoveredFile]:
    """Файлы из comments[].field_updates[] — ПРЕЖНИЕ версии вложений.

    Когда файл в поле заменяют, Pyrus оставляет в текущем значении поля
    только новую версию, а прежнюю показывает лишь в field_updates того
    комментария, которым замена сделана. Поэтому historical field_updates
    являются обязательным источником discovery, а не редким исключением.
    """
    found: list[DiscoveredFile] = []
    for c in comments or []:
        if not isinstance(c, dict):
            continue
        updates = c.get("field_updates")
        if not isinstance(updates, list):
            continue
        found.extend(
            _walk_fields_for_files(
                updates, location="field_update", comment_id=_as_int(c.get("id"))
            )
        )
    return found


def _extract_task_attachments(attachments: list) -> list[DiscoveredFile]:
    """Вложения верхнего уровня задачи (task.attachments)."""
    found: list[DiscoveredFile] = []
    for item in attachments or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        found.append(
            DiscoveredFile(
                pyrus_file_id=int(item["id"]),
                filename=item.get("name"),
                size_bytes=item.get("size"),
                md5=item.get("md5"),
                pyrus_version=item.get("version"),
                location="comment",
                root_id=_as_int(item.get("root_id")),
            )
        )
    return found


def _dedupe(files: list[DiscoveredFile]) -> list[DiscoveredFile]:
    """Один file_id — одна запись, но побеждает более полная.

    Одна и та же версия встречается и в текущем значении поля, и в
    field_updates. Если бы побеждала первая встреченная, связь root_id
    терялась бы из-за порядка обхода: у значения поля root_id есть, у
    того же файла в field_updates — не всегда.
    """
    best: dict[int, DiscoveredFile] = {}
    for f in files:
        prev = best.get(f.pyrus_file_id)
        if prev is None:
            best[f.pyrus_file_id] = f
            continue
        score_new = (
            (f.root_id is not None)
            + (f.field_name is not None)
            + (f.location == "field")
        )
        score_old = (
            (prev.root_id is not None)
            + (prev.field_name is not None)
            + (prev.location == "field")
        )
        if score_new > score_old:
            if f.root_id is None:
                f.root_id = prev.root_id
            best[f.pyrus_file_id] = f
        elif prev.root_id is None and f.root_id is not None:
            prev.root_id = f.root_id
    return list(best.values())


def discover_files_in_task_payload(full_task: dict[str, Any]) -> list[DiscoveredFile]:
    """full_task — ПОЛНЫЙ (не редактированный) payload задачи: normalized_payload
    для internal-источников, либо результат crypto.decrypt_payload для
    confidential+ (редактированная normalized_payload НЕ содержит value полей
    типа file — значения там намеренно вырезаны, раздел 4 Этапа G3)."""
    files = _walk_fields_for_files(full_task.get("fields") or [])
    files.extend(_extract_comment_files(full_task.get("comments") or []))
    files.extend(_extract_field_update_files(full_task.get("comments") or []))
    files.extend(_extract_task_attachments(full_task.get("attachments") or []))
    return _dedupe(files)


def declared_mime_from_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    guessed, _ = mimetypes.guess_type(filename)
    return guessed


def has_suspicious_extension(filename: str | None) -> bool:
    if not filename:
        return False
    lower = filename.lower()
    return any(lower.endswith(ext) for ext in _KNOWN_SUSPICIOUS_EXTENSIONS)

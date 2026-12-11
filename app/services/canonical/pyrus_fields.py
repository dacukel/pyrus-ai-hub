"""GATE E.4D.1C, раздел 16: типизированный разбор значений полей Pyrus.

ЗАЧЕМ ОТДЕЛЬНЫЙ МОДУЛЬ. Прежний разбор жил внутри сборщика доказательств
и обнулял `raw_value` для всего, что не скаляр. Из-за этого приложенный к
задаче файл становился невидим: вложения приходят СПИСКОМ объектов, а
список превращался в None. Починить это для одних только файлов
недостаточно — той же формой приходят таблицы, а словарями приходят
множественный выбор, каталог, человек и ссылка на задачу.

ТИПЫ ВЗЯТЫ ИЗ ДАННЫХ, А НЕ ИЗ ДОГАДКИ. Разбор 1500 задач дал такую
картину (частота по полям):

    text 20912 · file 16818 · multiple_choice 6844 · note 4139
    catalog 3882 · checkmark 3436 · date 3378 · table 2320 · money 2208
    phone 1708 · title 1555 · step 1180 · person 1169 · email 1124
    creation_date 469 · number 301 · form_link 297 · author 103
    due_date_time 17 · person_responsible 5 · status 3 · due_date 1

Непустых списков 6312, непустых словарей 5230. Формы значений:

    file:            [{id, md5, name, size, url, version}]
    table:           [{row_id, cells: [...]}]
    multiple_choice: {choice_id, choice_ids, choice_names}
    catalog:         {item_id, item_ids, headers, rows, values}
    person/author:   {id, first_name, last_name, email, type, ...}
    form_link:       {task_id, task_ids, subject}

ПРАВИЛО. Непустой list или dict никогда не превращается в None. Если
структура незнакома, значение сохраняется как есть с кодом
UNSUPPORTED_FIELD_STRUCTURE — молча терять данные хуже, чем признать, что
мы их пока не понимаем.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any

PARSER_VERSION = "gate_e4d1c_pyrus_fields_v1"

# --- коды причин -----------------------------------------------------------

REASON_OK = None
REASON_EMPTY = "EMPTY_VALUE"
REASON_UNSUPPORTED = "UNSUPPORTED_FIELD_STRUCTURE"
REASON_GROUP = "FIELD_GROUP_CONTAINER"

#: Типы, значение которых — контейнер для вложенных полей, а не данные.
GROUP_TYPES = frozenset({"title", "note"})

#: Типы-люди. Различаются семантикой (кто именно), но структура одна.
PERSON_TYPES = frozenset({"person", "author", "person_responsible"})

#: Типы-даты. Разделены, потому что смысл разный: дата документа, дата
#: создания и срок — не взаимозаменяемы (урок оси дат из GATE E.4C).
DATE_TYPES = frozenset({"date", "creation_date", "due_date", "due_date_time"})


@dataclass
class ParsedField:
    """Разобранное поле: и как пришло, и как понято."""

    field_id: Any
    field_name: str | None
    field_type: str | None
    raw_value: Any = None
    normalized_value: Any = None
    value_items: list[dict[str, Any]] = field(default_factory=list)
    source_path: str = ""
    depth: int = 0
    is_group: bool = False
    reason_code: str | None = None
    parser_version: str = PARSER_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "field_id": self.field_id,
            "name": self.field_name,
            "type": self.field_type,
            "raw_value": self.raw_value,
            "value": self.normalized_value,
            "normalized_value": self.normalized_value,
            "value_items": self.value_items,
            "source_path": self.source_path,
            "depth": self.depth,
            "is_group": self.is_group,
            "reason_code": self.reason_code,
            "parser_version": self.parser_version,
            "provenance": {
                "parser": PARSER_VERSION,
                "field_type": self.field_type,
                "source_path": self.source_path,
            },
        }


def _person_name(value: dict[str, Any]) -> str | None:
    parts = [value.get("first_name"), value.get("last_name")]
    name = " ".join(p for p in parts if p).strip()
    return name or value.get("email") or None


def _parse_file_list(items: list[Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """Вложения. Каждый файл — отдельный элемент, а не строка целиком."""
    parsed: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        parsed.append({
            "kind": "file",
            "id": item.get("id"),
            "name": item.get("name"),
            "size": item.get("size"),
            "version": item.get("version"),
            "md5": item.get("md5"),
            # URL сохраняем: без него документ не скачать, а он и есть
            # доказательство. Секретом он не является — доступ всё равно
            # проверяется Pyrus по токену вызывающего.
            "url": item.get("url"),
            "root_id": item.get("root_id"),
        })
    names = ", ".join(str(p["name"]) for p in parsed if p.get("name"))
    return (names or None), parsed


def _parse_table(rows: list[Any]) -> tuple[str | None, list[dict[str, Any]]]:
    """Таблица: строки со списком ячеек. Ячейки разбираются рекурсивно."""
    parsed: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        cells = []
        for cell in row.get("cells") or []:
            if not isinstance(cell, dict):
                continue
            sub = parse_field(cell, depth=0, path="table")
            cells.append({
                "field_id": cell.get("id"),
                "name": cell.get("name"),
                "type": cell.get("type"),
                "value": sub.normalized_value,
            })
        parsed.append({"kind": "table_row", "row_id": row.get("row_id"), "cells": cells})
    return (f"строк: {len(parsed)}" if parsed else None), parsed


def parse_field(item: dict[str, Any], *, depth: int = 0, path: str = "") -> ParsedField:
    """Разбирает одно поле Pyrus. Данные не теряются ни при каком типе."""
    field_id = item.get("id")
    name = item.get("name")
    ftype = item.get("type")
    value = item.get("value")
    source_path = f"{path}/{field_id}" if path else str(field_id)

    parsed = ParsedField(
        field_id=field_id, field_name=name, field_type=ftype,
        source_path=source_path, depth=depth,
    )

    if value is None:
        parsed.reason_code = REASON_EMPTY
        return parsed

    # --- вложенная группа полей --------------------------------------------
    if isinstance(value, dict) and "fields" in value:
        parsed.is_group = True
        parsed.reason_code = REASON_GROUP
        parsed.raw_value = None
        return parsed

    # raw_value сохраняется ВСЕГДА и как есть — именно его обнуление и
    # прятало вложения.
    parsed.raw_value = value

    # --- списки ------------------------------------------------------------
    if isinstance(value, list):
        if not value:
            parsed.reason_code = REASON_EMPTY
            parsed.normalized_value = None
            return parsed
        if ftype == "file":
            parsed.normalized_value, parsed.value_items = _parse_file_list(value)
            return parsed
        if ftype == "table":
            parsed.normalized_value, parsed.value_items = _parse_table(value)
            return parsed
        first = value[0]
        if isinstance(first, dict):
            # Незнакомая структура списка объектов: сохраняем целиком и
            # честно помечаем, что разбора для неё пока нет.
            parsed.value_items = [v for v in value if isinstance(v, dict)]
            parsed.normalized_value = f"элементов: {len(parsed.value_items)}"
            parsed.reason_code = REASON_UNSUPPORTED
            return parsed
        parsed.value_items = [{"kind": "scalar", "value": v} for v in value]
        parsed.normalized_value = ", ".join(str(v) for v in value)
        return parsed

    # --- словари -----------------------------------------------------------
    if isinstance(value, dict):
        if ftype == "multiple_choice" or "choice_names" in value:
            names = [n for n in (value.get("choice_names") or []) if n]
            parsed.normalized_value = ", ".join(names) or None
            parsed.value_items = [
                {"kind": "choice", "id": cid, "name": cname}
                for cid, cname in zip(
                    value.get("choice_ids") or [], value.get("choice_names") or [],
                    strict=False,
                )
            ]
            return parsed
        if ftype == "catalog" or "item_id" in value:
            values = [str(v) for v in (value.get("values") or []) if v]
            parsed.normalized_value = " | ".join(values) or None
            headers = value.get("headers") or []
            parsed.value_items = [{
                "kind": "catalog_item",
                "item_id": value.get("item_id"),
                "item_ids": value.get("item_ids"),
                # Колонки каталога — именованные, иначе «первое значение»
                # приходится угадывать по позиции.
                "columns": dict(zip(headers, values, strict=False)) if headers else {},
            }]
            return parsed
        if ftype in PERSON_TYPES or ("first_name" in value and "id" in value):
            parsed.normalized_value = _person_name(value)
            parsed.value_items = [{
                "kind": "person",
                "person_id": value.get("id"),
                "first_name": value.get("first_name"),
                "last_name": value.get("last_name"),
                "email": value.get("email"),
                "type": value.get("type"),
                "department_id": value.get("department_id"),
                "banned": value.get("banned"),
            }]
            return parsed
        if ftype == "form_link" or "task_ids" in value:
            parsed.normalized_value = value.get("subject") or str(value.get("task_id"))
            parsed.value_items = [{
                "kind": "linked_task",
                "task_id": value.get("task_id"),
                "task_ids": value.get("task_ids"),
                "subject": value.get("subject"),
            }]
            return parsed
        parsed.normalized_value = ", ".join(
            f"{k}={v}" for k, v in list(value.items())[:5] if v is not None
        ) or None
        parsed.value_items = [dict(value)]
        parsed.reason_code = REASON_UNSUPPORTED
        return parsed

    # --- скаляры -----------------------------------------------------------
    if ftype == "checkmark":
        parsed.normalized_value = str(value).lower() in ("checked", "true", "1")
        return parsed
    if ftype in DATE_TYPES and isinstance(value, str):
        parsed.normalized_value = value
        return parsed
    if isinstance(value, datetime.datetime | datetime.date):
        parsed.normalized_value = value.isoformat()
        return parsed
    parsed.normalized_value = value
    return parsed


def flatten_task_fields(
    fields: list[dict[str, Any]] | None, *, depth: int = 0, path: str = ""
) -> list[ParsedField]:
    """Разворачивает поля задачи, включая вложенные группы и таблицы."""
    out: list[ParsedField] = []
    for item in fields or []:
        parsed = parse_field(item, depth=depth, path=path)
        out.append(parsed)
        value = item.get("value")
        if isinstance(value, dict) and "fields" in value:
            out.extend(
                flatten_task_fields(
                    value.get("fields"), depth=depth + 1, path=parsed.source_path
                )
            )
    return out


def audit_values(fields: list[dict[str, Any]] | None) -> dict[str, int]:
    """Счётчики для account-wide аудита потерь (раздел 16)."""
    stats = {
        "total": 0, "null": 0, "scalar": 0,
        "nonempty_list": 0, "nonempty_dict": 0,
        "groups": 0, "unsupported": 0, "recovered": 0,
    }
    for parsed in flatten_task_fields(fields):
        stats["total"] += 1
        if parsed.is_group:
            stats["groups"] += 1
            continue
        if parsed.raw_value is None:
            stats["null"] += 1
            continue
        if isinstance(parsed.raw_value, list):
            stats["nonempty_list"] += 1
            stats["recovered"] += 1
        elif isinstance(parsed.raw_value, dict):
            stats["nonempty_dict"] += 1
            stats["recovered"] += 1
        else:
            stats["scalar"] += 1
        if parsed.reason_code == REASON_UNSUPPORTED:
            stats["unsupported"] += 1
    return stats

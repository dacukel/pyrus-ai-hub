"""Экспорт отфильтрованной выборки задач: CSV/XLSX/JSON.

Только безопасные redacted-поля (см. app.services.search_query) — никогда
полные комментарии, person objects, вложения, encrypted payload, секреты.
Защита от formula injection: значения, начинающиеся с =, +, -, @, экранируются
апострофом, чтобы Excel/LibreOffice не интерпретировали их как формулу.
"""

import csv
import datetime
import io
import json
from typing import Any

import openpyxl

_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@")

EXPORT_COLUMNS: tuple[str, ...] = (
    "task_id",
    "source",
    "created_at",
    "modified_at",
    "pyrus_step",
    "summary",
    "request_type",
    "category",
    "priority",
    "status",
    "confidence",
    "data_sufficient",
    "analysis_status",
)


def sanitize_cell(value: Any) -> Any:
    """Нейтрализует formula injection. Не трогает не-строковые значения."""
    if isinstance(value, str) and value[:1] in _FORMULA_TRIGGER_CHARS:
        return "'" + value
    return value


def _row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {col: sanitize_cell(row.get(col)) for col in EXPORT_COLUMNS}


def _strip_tzinfo_for_excel(value: Any) -> Any:
    """openpyxl не поддерживает timezone-aware datetime (Excel не хранит offset) —
    приводим к naive UTC, не меняя сами данные (все даты в БД уже хранятся в UTC)."""
    if isinstance(value, datetime.datetime) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    return value


def build_csv(rows: list[dict[str, Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(EXPORT_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(_row_to_dict(row))
    return buffer.getvalue().encode("utf-8-sig")


def build_xlsx(rows: list[dict[str, Any]]) -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Задачи"
    sheet.append(list(EXPORT_COLUMNS))
    for row in rows:
        safe_row = _row_to_dict(row)
        sheet.append([_strip_tzinfo_for_excel(safe_row.get(col)) for col in EXPORT_COLUMNS])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime.datetime | datetime.date):
        return value.isoformat()
    return str(value)


def build_json(rows: list[dict[str, Any]]) -> bytes:
    safe_rows = [_row_to_dict(row) for row in rows]
    return json.dumps(safe_rows, ensure_ascii=False, indent=2, default=_json_default).encode(
        "utf-8"
    )

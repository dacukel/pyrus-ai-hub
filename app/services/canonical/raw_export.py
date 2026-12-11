"""GATE E.4D.1C.3A, разделы 2/3/4: выгрузка сырых полей Pyrus.

ДВЕ РАСКЛАДКИ, ПОТОМУ ЧТО ДВА РАЗНЫХ ВОПРОСА.

  raw_long — одна строка на «задача + поле». Так отвечают на вопрос «что
             вообще лежит в этой форме» и так удобно искать значения.
  raw_wide — одна строка на задачу, поля в колонках. Так отвечают на
             вопрос «дай таблицу сотрудников с должностью и датой приёма».

ПОЧЕМУ КОЛОНКА НЕ МОЖЕТ ЗВАТЬСЯ ПРОСТО ИМЕНЕМ ПОЛЯ. «Сумма» встречается в
30 формах аккаунта, и это разные поля с разной семантикой. Колонка,
собранная по имени, молча сложила бы их в одну — а именно этого владелец и
не заметит в готовом файле. Поэтому идентификатор колонки —
<Форма>::<field_id>::<Имя>, а совпадение имён при разных field_id
объявляется на отдельном листе как SEMANTIC_NAME_COLLISION.

ВЫБОР ПОЛЯ НЕ УГАДЫВАЕТСЯ. Если запрошенное имя встречается в нескольких
формах или под разными идентификаторами, поле не выбирается наугад:
возвращается список кандидатов и причина, по которой выбор невозможен.
"""

from __future__ import annotations

import datetime
import io
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from app.services.canonical import raw_query

LAYOUT_RAW_LONG = "raw_long"
LAYOUT_RAW_WIDE = "raw_wide"
SUPPORTED_RAW_LAYOUTS = (LAYOUT_RAW_LONG, LAYOUT_RAW_WIDE)

DATA_SCOPE_RAW_FORMS = "raw_pyrus_forms"
DOMAIN_RAW = "raw_pyrus"

SHEET_DATA = "Данные"
SHEET_FIELDS = "Поля"
SHEET_AMBIGUITY = "Неоднозначности"
SHEET_PROVENANCE = "Провенанс"
SHEET_ORDER = (SHEET_DATA, SHEET_FIELDS, SHEET_AMBIGUITY, SHEET_PROVENANCE)

RAW_LONG_COLUMNS = (
    "task_id", "form_id", "source_id", "source_name",
    "created_at", "modified_at", "closed_at", "archived",
    "field_id", "field_name", "field_type", "field_group", "source_path",
    "raw_value", "normalized_typed_value", "value_items",
    "mapping_status", "canonical_role", "mapping_version", "reason_code",
    "provenance", "pyrus_url",
)

AMBIGUOUS_FIELD_NAME = "AMBIGUOUS_FIELD_NAME"


def _group_of(source_path: str | None) -> str | None:
    """Группа/таблица, в которой лежит поле, — первый сегмент пути."""
    if not source_path:
        return None
    parts = [p for p in str(source_path).split("/") if p]
    return parts[0] if len(parts) > 1 else None


def resolve_requested_fields(
    db: Session,
    *,
    form_ids: list[int] | None,
    requested_field_names: list[str] | None,
) -> dict[str, Any]:
    """Раздел 4: разрешает имена полей в идентификаторы, не угадывая.

    Имя, встречающееся в нескольких формах или под разными
    идентификаторами, не разрешается автоматически — возвращаются
    кандидаты и причина.
    """
    if not requested_field_names:
        return {"resolved": [], "ambiguous": []}

    resolved: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    wanted_forms = {str(f) for f in (form_ids or [])}

    for name in requested_field_names:
        collisions = raw_query.find_name_collisions(db, name)
        matches = collisions["matches"]
        if wanted_forms:
            matches = [m for m in matches if str(m["form_id"]) in wanted_forms]

        field_ids = {str(m["field_id"]) for m in matches}
        forms = {str(m["form_id"]) for m in matches}

        if not matches:
            ambiguous.append({
                "field_name": name, "reason": "FIELD_NAME_NOT_FOUND",
                "candidate_field_ids": [], "candidate_forms": [],
                "semantic_collision": False,
                "detail": "поле с таким именем не найдено в снимках шаблонов",
            })
        elif len(field_ids) == 1 and len(forms) <= 1:
            resolved.append({
                "field_name": name, "field_id": next(iter(field_ids)),
                "form_id": next(iter(forms)) if forms else None,
                "field_key": matches[0]["field_key"],
            })
        else:
            ambiguous.append({
                "field_name": name,
                "reason": AMBIGUOUS_FIELD_NAME,
                "candidate_field_ids": sorted(field_ids),
                "candidate_forms": sorted(forms),
                "semantic_collision": len(forms) > 1,
                "detail": (
                    "имя встречается в нескольких формах или под разными "
                    "идентификаторами; поле не выбирается наугад — уточните "
                    "form_id или requested_field_ids"
                ),
                "candidates": matches[:20],
            })
    return {"resolved": resolved, "ambiguous": ambiguous}


def build_raw_rows(
    db: Session,
    *,
    form_ids: list[int] | None = None,
    source_ids: list[int] | None = None,
    field_ids: list[str] | None = None,
    field_names: list[str] | None = None,
    include_unmapped: bool = True,
    include_archived: bool = False,
    include_empty: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    """Строки raw_long плюс разбор неоднозначных имён."""
    selection = resolve_requested_fields(
        db, form_ids=form_ids, requested_field_names=field_names)

    effective_ids = list(field_ids or [])
    effective_ids += [r["field_id"] for r in selection["resolved"]]

    result = raw_query.query_raw_fields(db, raw_query.RawFilters(
        form_ids=form_ids, source_ids=source_ids,
        field_ids=effective_ids or None,
        # Имена передаём только те, что НЕ разрешились однозначно: иначе
        # неоднозначное имя молча вернуло бы поля из чужих форм.
        field_names=None,
        include_unmapped=include_unmapped,
        include_archived=include_archived,
        include_empty=include_empty,
        limit=limit,
    ))

    rows: list[dict[str, Any]] = []
    for r in result["rows"]:
        row = {k: r.get(k) for k in RAW_LONG_COLUMNS if k in r}
        row["field_group"] = _group_of(r.get("source_path"))
        row["pyrus_url"] = f"https://pyrus.com/t#id{r['task_id']}"
        row["field_key"] = r.get("field_key")
        rows.append(row)

    return {
        "rows": rows,
        "field_selection": selection,
        "semantic_name_collisions": result["semantic_name_collisions"],
        "tasks_scanned": result["tasks_scanned"],
        "tasks_without_raw_payload": result["tasks_without_raw_payload"],
        "mapped_field_rows": result["mapped_field_rows"],
        "unmapped_field_rows": result["unmapped_field_rows"],
        "truncated": result["truncated"],
        "limit_applied": result["limit_applied"],
        "contract_version": result["contract_version"],
        "parser_version": result["parser_version"],
        "as_of": result["as_of"],
    }


def to_wide(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Разворачивает raw_long в одну строку на задачу.

    Колонки именуются стабильным ключом, а не именем поля: объединять
    «Сумма» из разных форм в одну колонку нельзя.
    """
    by_task: dict[int, dict[str, Any]] = {}
    columns: dict[str, dict[str, Any]] = {}

    for r in rows:
        task_id = r["task_id"]
        base = by_task.setdefault(task_id, {
            "task_id": task_id, "form_id": r.get("form_id"),
            "source_id": r.get("source_id"), "source_name": r.get("source_name"),
            "created_at": r.get("created_at"), "modified_at": r.get("modified_at"),
            "closed_at": r.get("closed_at"), "archived": r.get("archived"),
            "pyrus_url": r.get("pyrus_url"),
        })
        key = r.get("field_key") or raw_query.stable_field_key(
            r.get("source_name"), r.get("field_id"), r.get("field_name"))
        columns.setdefault(key, {
            "field_key": key, "field_id": r.get("field_id"),
            "field_name": r.get("field_name"), "field_type": r.get("field_type"),
            "form_id": r.get("form_id"), "source_name": r.get("source_name"),
            "mapping_status": r.get("mapping_status"),
            "canonical_role": r.get("canonical_role"),
        })
        value = r.get("normalized_typed_value")
        if value in (None, ""):
            value = r.get("raw_value")
        base[key] = value

    ordered = sorted(columns)
    return {
        "rows": [by_task[t] for t in sorted(by_task)],
        "value_columns": ordered,
        "column_meta": [columns[k] for k in ordered],
    }


# --- книга -----------------------------------------------------------------


def _cell(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, list | tuple):
        return ", ".join(str(x) for x in v)[:600]
    if isinstance(v, dict):
        import json

        return json.dumps(v, ensure_ascii=False)[:600]
    if isinstance(v, int | float | bool):
        return v
    return str(v)[:1000]


def _table(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r in rows:
        ws.append([_cell(v) for v in r])
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(
            max(len(str(h)) + 3, 14), 48)
    if rows:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"


def render_raw_workbook(payload: dict[str, Any], *, layout: str) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)

    ws = wb.create_sheet(SHEET_DATA)
    if layout == LAYOUT_RAW_WIDE:
        wide = payload["wide"]
        base_cols = ["task_id", "form_id", "source_id", "source_name",
                     "created_at", "modified_at", "closed_at", "archived",
                     "pyrus_url"]
        headers = base_cols + wide["value_columns"]
        _table(ws, headers, [[r.get(c) for c in headers] for r in wide["rows"]])
    else:
        headers = [*RAW_LONG_COLUMNS, "field_key"]
        _table(ws, headers, [[r.get(c) for c in headers] for r in payload["rows"]])

    # --- поля --------------------------------------------------------------
    ws = wb.create_sheet(SHEET_FIELDS)
    meta = payload.get("wide", {}).get("column_meta")
    if meta is None:
        seen: dict[str, dict[str, Any]] = {}
        for r in payload["rows"]:
            k = r.get("field_key")
            if k and k not in seen:
                seen[k] = {
                    "field_key": k, "field_id": r.get("field_id"),
                    "field_name": r.get("field_name"),
                    "field_type": r.get("field_type"),
                    "form_id": r.get("form_id"),
                    "source_name": r.get("source_name"),
                    "mapping_status": r.get("mapping_status"),
                    "canonical_role": r.get("canonical_role"),
                }
        meta = [seen[k] for k in sorted(seen)]
    cols = ["field_key", "field_id", "field_name", "field_type", "form_id",
            "source_name", "mapping_status", "canonical_role"]
    _table(ws, cols, [[m.get(c) for c in cols] for m in meta])

    # --- неоднозначности ---------------------------------------------------
    ws = wb.create_sheet(SHEET_AMBIGUITY)
    amb_rows: list[list[Any]] = []
    for c in payload.get("semantic_name_collisions") or []:
        amb_rows.append([
            "SEMANTIC_NAME_COLLISION", c.get("field_name"),
            ", ".join(c.get("distinct_field_keys") or [])[:400],
            c.get("detail") or c.get("reason_code"),
        ])
    for a in (payload.get("field_selection") or {}).get("ambiguous", []):
        amb_rows.append([
            a.get("reason"), a.get("field_name"),
            "поля: {}; формы: {}".format(
                ", ".join(a.get("candidate_field_ids") or []),
                ", ".join(a.get("candidate_forms") or [])),
            a.get("detail"),
        ])
    if not amb_rows:
        amb_rows = [["NO_AMBIGUITY", None, None,
                     "имена запрошенных полей разрешились однозначно"]]
    _table(ws, ["Класс", "Имя поля", "Кандидаты", "Пояснение"], amb_rows)

    # --- провенанс ---------------------------------------------------------
    ws = wb.create_sheet(SHEET_PROVENANCE)
    prov = [[k, v] for k, v in payload.items()
            if not isinstance(v, list | dict)]
    prov.append(["layout", layout])
    prov.append(["", ""])
    prov.append(["ОГРАНИЧЕНИЕ", (
        "Неразмеченное поле доступно, но его каноническая роль не "
        "подтверждена: использовать значение как оклад, платёж или иной "
        "показатель без подтверждения семантики нельзя.")])
    _table(ws, ["Параметр", "Значение"], prov)

    assert [w.title for w in wb.worksheets] == list(SHEET_ORDER)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_raw_export(
    db: Session,
    *,
    layout: str = LAYOUT_RAW_LONG,
    form_ids: list[int] | None = None,
    source_ids: list[int] | None = None,
    field_ids: list[str] | None = None,
    field_names: list[str] | None = None,
    include_unmapped: bool = True,
    include_archived: bool = False,
    limit: int = 500,
) -> dict[str, Any]:
    payload = build_raw_rows(
        db, form_ids=form_ids, source_ids=source_ids, field_ids=field_ids,
        field_names=field_names, include_unmapped=include_unmapped,
        include_archived=include_archived, limit=limit)
    payload["layout_used"] = layout
    payload["data_scope_used"] = DATA_SCOPE_RAW_FORMS
    payload["row_count"] = len(payload["rows"])
    if layout == LAYOUT_RAW_WIDE:
        payload["wide"] = to_wide(payload["rows"])
        payload["row_count"] = len(payload["wide"]["rows"])
        payload["value_column_count"] = len(payload["wide"]["value_columns"])
    payload["generated_at"] = datetime.datetime.now(datetime.UTC).isoformat()
    payload["sheet_names"] = list(SHEET_ORDER)
    return payload

"""GATE E.4D.1C, разделы 5/7/8/9/10: книга выгрузки из шести листов.

ЗАЧЕМ ШЕСТЬ ЛИСТОВ, А НЕ ОДИН. Файл с одними платежами невозможно
проверить: по нему не видно ни какие источники участвовали, ни насколько
заполнено каждое поле, ни где Hub расходится со старой книгой. Именно так
и выглядела прежняя выгрузка — достоверной на вид и непроверяемой по
существу.

  Платежи             — привычный человеку вид;
  Канонические данные — то же самое без потерь семантики;
  Провенанс           — откуда взяты цифры;
  Фильтры             — что именно спрашивали;
  Покрытие            — насколько заполнено каждое поле;
  Расхождения         — что не сошлось и почему.

Лист «Покрытие» существует ради одной фразы, которую нельзя говорить
владельцу: «поля выгружены». Поле может присутствовать в файле и быть
пустым у 99% строк — и это надо показывать числом, а не умалчивать.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from app.services.canonical import export_profiles as profiles
from app.services.canonical import reconciliation
from app.services.canonical.dataset_builder import _escape_formula_injection

_MONEY_FIELDS = frozenset({"amount", "Сумма", "vat_amount"})
_DATE_FIELDS = frozenset({
    "payment_date", "payment_due_date", "Дата платежки", "document_date",
})


def _cell_value(value: Any) -> Any:
    """Значение для ячейки: числа числами, даты датами, остальное текстом."""
    if value is None:
        return None
    if isinstance(value, Decimal | int | float | bool):
        return value
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, list | tuple):
        return _escape_formula_injection(", ".join(str(v) for v in value))
    if isinstance(value, dict):
        import json

        return _escape_formula_injection(json.dumps(value, ensure_ascii=False)[:500])
    return _escape_formula_injection(str(value))


def _write_table(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for row in rows:
        ws.append([_cell_value(v) for v in row])

    for idx, name in enumerate(headers, start=1):
        letter = get_column_letter(idx)
        if name in _MONEY_FIELDS:
            for cell in ws[letter][1:]:
                cell.number_format = "#,##0.00"
            ws.column_dimensions[letter].width = 16
        elif name in _DATE_FIELDS:
            for cell in ws[letter][1:]:
                cell.number_format = "yyyy-mm-dd"
            ws.column_dimensions[letter].width = 13
        else:
            ws.column_dimensions[letter].width = min(max(len(str(name)) + 4, 14), 44)

    if rows:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"


def _hyperlink_column(ws: Any, headers: list[str], names: tuple[str, ...]) -> None:
    for name in names:
        if name not in headers:
            continue
        col = headers.index(name) + 1
        for r in range(2, ws.max_row + 1):
            cell = ws.cell(row=r, column=col)
            if isinstance(cell.value, str) and cell.value.startswith("http"):
                cell.hyperlink = cell.value
                cell.style = "Hyperlink"


#: Смысловой тип колонки — чтобы «0% заполнено» читалось по-разному для
#: денег, дат и свободного текста.
_SEMANTIC_TYPES = {
    "amount": "money", "vat_amount": "money", "Сумма": "money",
    "payment_date": "date", "payment_due_date": "date", "document_date": "date",
    "Дата платежки": "date",
    "task_id": "identity", "form_id": "identity", "source_id": "identity",
    "counterparty_id": "identity", "payer_legal_entity_id": "identity",
    "counterparty_inn": "identity", "counterparty_kpp": "identity",
    "pyrus_url": "link", "Ссылка": "link",
    "confidence": "score", "counterparty_confidence": "score",
    "payer_confidence": "score", "approver_confidence": "score",
    "initiator_confidence": "score",
}


def _semantic_type(canonical: str) -> str:
    if canonical in _SEMANTIC_TYPES:
        return _SEMANTIC_TYPES[canonical]
    if canonical.endswith("_id"):
        return "identity"
    if canonical.endswith(("_reason", "_source", "_status")):
        return "provenance"
    if canonical.endswith("_raw"):
        return "raw"
    return "text"


def _quality_status(percent: float, canonical: str) -> str:
    """Как читать это число. «Пусто» и «пусто по известной причине» — разное."""
    if canonical in profiles.KNOWN_EMPTY_COLUMNS:
        return "NOT_AVAILABLE_BY_DESIGN"
    if percent >= 99.0:
        return "COMPLETE"
    if percent >= 80.0:
        return "MOSTLY_POPULATED"
    if percent > 0.0:
        return "SPARSE"
    return "EMPTY"


def compute_field_coverage(
    rows: list[dict[str, Any]],
    columns: list[str],
    field_map: dict[str, str],
    *,
    limitations: dict[str, str] | None = None,
    mapping_version: str | None = None,
) -> list[dict[str, Any]]:
    """Заполненность каждой запрошенной колонки — числом, а не словом.

    GATE E.4D.1C.1, раздел 5: к проценту добавлены смысловой тип, разрез
    по формам и статус качества. Без разреза по формам «95%» скрывает,
    что одна форма заполняет поле всегда, а другая — никогда, и именно
    так выглядели потерянные 973 назначения платежа.
    """
    total = len(rows)
    limitations = limitations if limitations is not None else profiles.layout_limitations(
        profiles.LAYOUT_XLSM
    )
    coverage: list[dict[str, Any]] = []
    for column in columns:
        canonical = field_map.get(column, column)
        nonnull = sum(1 for r in rows if r.get(canonical) not in (None, ""))
        reasons: dict[str, int] = {}
        empty_by_form: dict[Any, int] = {}
        total_by_form: dict[Any, int] = {}
        for r in rows:
            form = r.get("form_id")
            total_by_form[form] = total_by_form.get(form, 0) + 1
            if r.get(canonical) in (None, ""):
                code = r.get(f"{canonical}_reason") or profiles.KNOWN_EMPTY_COLUMNS.get(
                    canonical, "VALUE_EMPTY_IN_SOURCE"
                )
                reasons[code] = reasons.get(code, 0) + 1
                empty_by_form[form] = empty_by_form.get(form, 0) + 1
        percent = round(100.0 * nonnull / total, 2) if total else 0.0
        worst = sorted(
            ((f, empty_by_form.get(f, 0), total_by_form[f]) for f in total_by_form),
            key=lambda x: (-(x[1] / x[2] if x[2] else 0), -x[1]),
        )[:3]
        coverage.append({
            "requested_field": column,
            "canonical_field": canonical,
            "semantic_type": _semantic_type(canonical),
            "rows_total": total,
            "rows_nonnull": nonnull,
            "coverage_percent": percent,
            "reason_code_counts": "; ".join(
                f"{k}={v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:4]
            ),
            "empty_by_form": "; ".join(
                f"{f}: {e}/{t}" for f, e, t in worst if e
            ),
            "mapping_version": mapping_version or "",
            "known_limitations": limitations.get(column, ""),
            "data_quality_status": _quality_status(percent, canonical),
        })
    return coverage


_COVERAGE_HEADERS = [
    "requested_field", "canonical_field", "semantic_type", "rows_total",
    "rows_nonnull", "coverage_percent", "reason_code_counts", "empty_by_form",
    "mapping_version", "known_limitations", "data_quality_status",
]


def render_workbook(
    *,
    rows: list[dict[str, Any]],
    layout: str,
    meta: dict[str, Any],
    source_coverage: list[dict[str, Any]],
    discrepancies: list[dict[str, Any]] | None = None,
) -> bytes:
    """Собирает книгу из шести листов в зафиксированном порядке."""
    import io

    wb = Workbook()
    wb.remove(wb.active)

    columns = profiles.layout_columns(layout)
    field_map = profiles.layout_field_map(layout)
    limitations = profiles.layout_limitations(layout)

    # --- 1. Платежи --------------------------------------------------------
    ws = wb.create_sheet(profiles.SHEET_PAYMENTS)
    payment_rows = [[r.get(field_map.get(c, c)) for c in columns] for r in rows]
    _write_table(ws, columns, payment_rows)
    _hyperlink_column(ws, columns, ("Ссылка", "pyrus_url"))

    # --- 2. Канонические данные -------------------------------------------
    ws = wb.create_sheet(profiles.SHEET_CANONICAL)
    canon_cols = list(profiles.CANONICAL_COLUMNS)
    _write_table(ws, canon_cols, [[r.get(c) for c in canon_cols] for r in rows])
    _hyperlink_column(ws, canon_cols, ("pyrus_url",))

    # --- 3. Провенанс ------------------------------------------------------
    ws = wb.create_sheet(profiles.SHEET_PROVENANCE)
    prov = [[k, v] for k, v in meta.items() if not isinstance(v, list | dict)]
    prov.append(["", ""])
    prov.append(["Ограничения legacy-колонок", ""])
    for column, note in limitations.items():
        prov.append([column, note])
    _write_table(ws, ["Параметр", "Значение"], prov)

    # --- 4. Фильтры --------------------------------------------------------
    ws = wb.create_sheet(profiles.SHEET_FILTERS)
    filters = meta.get("filters_applied") or {}
    _write_table(ws, ["Фильтр", "Значение"],
                 [[k, v] for k, v in filters.items()])

    # --- 5. Покрытие -------------------------------------------------------
    #
    # Раздел 5: считаются ОБЕ матрицы независимо от выбранной раскладки.
    # Иначе при layout=xlsm канонический лист присутствует в файле, но его
    # заполненность нигде не измерена — а «поля выгружены» звучит
    # одинаково и при 100%, и при 0,7%.
    ws = wb.create_sheet(profiles.SHEET_COVERAGE)
    mapping_version = str(next(
        (r.get("mapping_version") for r in rows if r.get("mapping_version")), ""
    ))

    ws.append(["ЗНАМЕНАТЕЛЬ И ОБЛАСТЬ"])
    ws["A1"].font = Font(bold=True)
    for key in ("data_scope_used", "layout_used", "scope", "date_axis_used",
                "boundary_semantics", "row_count", "generated_at",
                "query_hash", "task_ids_hash"):
        if key in meta:
            ws.append([key, _cell_value(meta[key])])
    ws.append(["coverage_denominator", len(rows)])
    ws.append(["coverage_basis", "FULL_QUERY_RESULT"])
    ws.append([])

    def _matrix(title: str, cols: list[str], fmap: dict[str, str],
                lims: dict[str, str]) -> None:
        header_row = ws.max_row + 1
        ws.append([title])
        ws.cell(row=header_row, column=1).font = Font(bold=True)
        ws.append(_COVERAGE_HEADERS)
        for cell in ws[ws.max_row]:
            cell.font = Font(bold=True)
        for c in compute_field_coverage(
            rows, cols, fmap, limitations=lims, mapping_version=mapping_version
        ):
            ws.append([_cell_value(c[h]) for h in _COVERAGE_HEADERS])
        ws.append([])

    _matrix(f"МАТРИЦА ВЫБРАННОЙ РАСКЛАДКИ ({layout})", columns, field_map, limitations)
    if layout != profiles.LAYOUT_CANONICAL:
        _matrix(
            "МАТРИЦА КАНОНИЧЕСКОГО ЛИСТА",
            list(profiles.CANONICAL_COLUMNS),
            {name: name for name in profiles.CANONICAL_COLUMNS},
            {},
        )
    else:
        _matrix(
            "МАТРИЦА КОЛОНОК СТАРОЙ КНИГИ",
            profiles.layout_columns(profiles.LAYOUT_XLSM),
            profiles.layout_field_map(profiles.LAYOUT_XLSM),
            profiles.layout_limitations(profiles.LAYOUT_XLSM),
        )

    ws.append(["ИСТОЧНИКИ"])
    ws.cell(row=ws.max_row, column=1).font = Font(bold=True)
    ws.append(["source_id", "form_id", "source_name", "access_status",
               "payment_fact_count", "included_reason", "excluded_reason"])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)
    for s in source_coverage:
        ws.append([
            s.get("source_id"), s.get("form_id"), s.get("source_name"),
            s.get("access_status"), s.get("payment_fact_count"),
            s.get("included_reason"), s.get("excluded_reason"),
        ])
    for idx in range(1, len(_COVERAGE_HEADERS) + 1):
        ws.column_dimensions[get_column_letter(idx)].width = 22

    # --- 6. Расхождения ----------------------------------------------------
    #
    # Раздел 4: лист наполняется реальными строками. Заглушки
    # «NO_DISCREPANCIES / not_requested» здесь больше нет — она выдавала
    # «сверку не просили» за «сверено, расхождений нет». Когда проверять
    # нечего, это говорит отдельный класс RECONCILIATION_NOT_REQUESTED,
    # который формирует reconciliation.build_discrepancies().
    ws = wb.create_sheet(profiles.SHEET_DISCREPANCIES)
    disc_headers = list(reconciliation.DISCREPANCY_COLUMNS)
    disc_rows = [[d.get(h) for h in disc_headers] for d in (discrepancies or [])]
    if not disc_rows:
        disc_rows = [[None] * len(disc_headers)]
        disc_rows[0][disc_headers.index("classification")] = (
            reconciliation.RECONCILIATION_NOT_REQUESTED
        )
        disc_rows[0][disc_headers.index("reason")] = (
            "сверка не запускалась: строки листа не формировались"
        )
        disc_rows[0][disc_headers.index("review_status")] = "not_applicable"
    _write_table(ws, disc_headers, disc_rows)
    _hyperlink_column(ws, disc_headers, ("pyrus_url",))

    assert [w.title for w in wb.worksheets] == list(profiles.SHEET_ORDER), (
        "порядок листов зафиксирован контрактом раздела 5"
    )

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()

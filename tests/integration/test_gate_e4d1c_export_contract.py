"""GATE E.4D.1C: контракт владельческой выгрузки.

Гейт закрывает три класса умолчаний, каждый из которых уже вводил в
заблуждение:

  * просьба «покажи в привычном виде» молча сужала ДАННЫЕ до того, что
    нашёл старый макрос — раскладка была связана с областью;
  * файл не показывал, насколько заполнено каждое поле, поэтому «поля
    выгружены» звучало одинаково и при 100%, и при 0,7%;
  * две колонки старой книги перегружены (бюджет + регулярность; номер
    шага + роль), и канонический слой повторял эту склейку.
"""

from __future__ import annotations

import io

from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.integrations.mcp_v2 import business_tools as bt
from app.services.artifacts import delivery
from app.services.canonical import export_profiles as profiles

WINDOW = {"date_from": "2025-12-01", "date_to": "2026-07-21"}
BASE = {"domain": "financial", "format": "xlsx", "role": "owner", "limit": 5000}


# --------------------------------------------------------------------------
# Раздел 2: область данных и раскладка независимы
# --------------------------------------------------------------------------


def test_layout_does_not_change_row_set(db_session: Session) -> None:
    """Раскладка задаёт КОЛОНКИ и не смеет трогать СТРОКИ.

    Это и был живой дефект: «сделай в формате старой книги» приводило к
    выгрузке только того, что нашёл макрос, — а он опрашивал Pyrus по
    дате создания задачи, а не по дате платежа.
    """
    canonical = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="canonical",
        **BASE, **WINDOW,
    )
    legacy = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="xlsm_v2_1_compatible",
        **BASE, **WINDOW,
    )
    assert "error" not in canonical, canonical.get("error")
    assert "error" not in legacy, legacy.get("error")

    assert canonical["row_count"] == legacy["row_count"]
    assert canonical["task_ids_hash"] == legacy["task_ids_hash"]
    assert canonical["totals_by_currency"] == legacy["totals_by_currency"]
    assert canonical["layout_used"] != legacy["layout_used"]


def test_data_scope_does_change_row_set(db_session: Session) -> None:
    """Область данных обязана реально сужать выборку."""
    all_rows = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="canonical",
        format="json", domain="financial", role="owner", limit=5000, **WINDOW,
    )
    one_form = bt.export_dataset_tool(
        db_session, data_scope="explicit_form_ids", explicit_form_ids=[700005],
        layout="canonical", format="json", domain="financial", role="owner",
        limit=5000, **WINDOW,
    )
    assert one_form["row_count"] < all_rows["row_count"]

    expected = db_session.execute(
        text(
            """
            SELECT count(*) FROM payment_facts pf
            JOIN pyrus_tasks t ON t.id = pf.task_id
            WHERE t.form_id = 700005
              AND pf.payment_date BETWEEN :a AND :b
              AND pf.validation_status = 'valid'
            """
        ),
        {"a": WINDOW["date_from"], "b": WINDOW["date_to"]},
    ).scalar_one()
    assert one_form["row_count"] == expected


def test_unknown_form_yields_empty_not_everything(db_session: Session) -> None:
    """Фильтр, который «не сработал», не должен выглядеть как успех."""
    result = bt.export_dataset_tool(
        db_session, data_scope="explicit_form_ids", explicit_form_ids=[7000000001],
        layout="canonical", format="json", domain="financial", role="owner",
        limit=5000, **WINDOW,
    )
    assert result["row_count"] == 0


def test_invalid_scope_and_layout_are_named(db_session: Session) -> None:
    bad_scope = bt.export_dataset_tool(
        db_session, data_scope="нет такой", layout="canonical", **BASE, **WINDOW
    )
    assert "error" in bad_scope
    assert "supported_data_scopes" in bad_scope

    bad_layout = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="нет такой",
        **BASE, **WINDOW,
    )
    assert "error" in bad_layout
    assert "supported_layouts" in bad_layout


# --------------------------------------------------------------------------
# Разделы 5/7/8/9: шесть листов
# --------------------------------------------------------------------------


def _workbook(db_session: Session, **kwargs):
    result = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all",
        layout=kwargs.pop("layout", "xlsm_v2_1_compatible"),
        **BASE, date_from="2026-08-21", date_to="2026-08-21",
    )
    assert "error" not in result, result.get("error")
    token = result["secure_download_url"].rsplit("/", 1)[-1]
    _row, content = delivery.resolve_for_download(db_session, token)
    return result, load_workbook(io.BytesIO(content))


def _coverage_rows(ws) -> dict[str, dict]:
    """Строки матриц покрытия, найденные по заголовку.

    GATE E.4D.1C.1, раздел 5 добавил на лист блок знаменателя и ВТОРУЮ
    матрицу, поэтому заголовок больше не лежит в первой строке. Ищем его
    по содержимому, а не по номеру строки: иначе тест ломается при любой
    перестановке блоков, ничего не говоря о существе.
    """
    out: dict[str, dict] = {}
    header: list[str] | None = None
    for r in range(1, ws.max_row + 1):
        first = ws.cell(r, 1).value
        if first == "requested_field":
            header = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
            continue
        if first in (None, "") or header is None:
            continue
        values = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
        entry = {h: v for h, v in zip(header, values, strict=False) if h}
        if "coverage_percent" in entry and entry.get("canonical_field") is not None:
            out.setdefault(str(first), entry)
    return out


def test_workbook_has_six_sheets_in_fixed_order(db_session: Session) -> None:
    result, wb = _workbook(db_session)
    assert wb.sheetnames == list(profiles.SHEET_ORDER)
    assert result["sheet_names"] == list(profiles.SHEET_ORDER)


def test_legacy_layout_uses_human_column_names(db_session: Session) -> None:
    _result, wb = _workbook(db_session)
    header = [c.value for c in wb[profiles.SHEET_PAYMENTS][1]]
    for column in ("Тип перевода", "Дата платежки", "№ платежки", "Сумма",
                   "Назначение", "Объект", "Ссылка", "В бюджете?..", "Согласующий"):
        assert column in header, f"колонка старой книги отсутствует: {column}"


def test_requested_blank_columns_are_kept_with_reason(db_session: Session) -> None:
    """Раздел 10: запрошенная колонка не исчезает молча.

    «Банк» и «Подписант» в Pyrus не заполнены ни разу. Убрать их значит
    ответить не на тот вопрос; оставить без объяснения — заставить
    гадать. Поэтому колонка остаётся, а причина называется.
    """
    _result, wb = _workbook(db_session)
    header = [c.value for c in wb[profiles.SHEET_PAYMENTS][1]]
    assert "Банк" in header and "Подписант" in header

    rows = _coverage_rows(wb[profiles.SHEET_COVERAGE])
    for column in ("Банк", "Подписант"):
        entry = rows.get(column)
        assert entry is not None, f"{column}: строки покрытия нет"
        assert entry["coverage_percent"] == 0, (
            f"{column}: ожидалось нулевое покрытие, получено {entry['coverage_percent']}"
        )
        reasons = entry["reason_code_counts"]
        assert reasons and profiles.NOT_AVAILABLE in str(reasons), (
            f"{column}: причина пустоты не названа ({reasons})"
        )


def test_coverage_sheet_reports_real_percentages(db_session: Session) -> None:
    """Лист покрытия существует, чтобы нельзя было сказать «поля выгружены»."""
    _result, wb = _workbook(db_session)
    rows = _coverage_rows(wb[profiles.SHEET_COVERAGE])
    assert "Дата платежки" in rows and "Сумма" in rows
    for entry in rows.values():
        for column in ("canonical_field", "rows_total", "rows_nonnull",
                       "coverage_percent"):
            assert column in entry, f"в матрице нет колонки {column}"
        break


def test_canonical_sheet_separates_overloaded_fields(db_session: Session) -> None:
    """Разделы 11/13: канонический лист не повторяет склейку старой книги."""
    _result, wb = _workbook(db_session, layout="canonical")
    header = [c.value for c in wb[profiles.SHEET_CANONICAL][1]]
    for column in ("budget_status", "payment_regularity",
                   "legacy_stage_raw", "current_step_number", "current_step_name",
                   "initiator_person", "initiator_role",
                   "current_approver", "last_approved_by", "legacy_approver_raw"):
        assert column in header, f"каноническое поле отсутствует: {column}"


# --------------------------------------------------------------------------
# Раздел 11: разбор перегруженной колонки
# --------------------------------------------------------------------------


def test_budget_and_regularity_never_share_a_field() -> None:
    """Одно значение — либо бюджет, либо регулярность, но не оба."""
    budget, regularity = profiles.split_budget_and_regularity("В бюджете")
    assert budget == "В бюджете" and regularity is None

    budget, regularity = profiles.split_budget_and_regularity("Регулярные(автоматические)")
    assert budget is None and regularity == "Регулярные (автоматические)"

    budget, regularity = profiles.split_budget_and_regularity("Нерегулярные")
    assert budget is None and regularity == "Нерегулярные"

    # Незнакомое значение не раскладывается наугад.
    assert profiles.split_budget_and_regularity("Статья расходов X") == (None, None)
    assert profiles.split_budget_and_regularity(None) == (None, None)


def test_stage_split_keeps_number_and_text_apart() -> None:
    """Раздел 13: «5 Бухгалтер по затратам» — это номер И роль, не название."""
    assert profiles.split_stage("5 Бухгалтер по затратам общепит") == (
        5, "Бухгалтер по затратам общепит"
    )
    assert profiles.split_stage("4 Иванов") == (4, "Иванов")
    # Без номера впереди — текст остаётся целиком, номер не выдумывается.
    assert profiles.split_stage("Бухгалтер") == (None, "Бухгалтер")
    assert profiles.split_stage(None) == (None, None)


# --------------------------------------------------------------------------
# Раздел 4: покрытие источников
# --------------------------------------------------------------------------


def test_source_coverage_is_reported(db_session: Session) -> None:
    result = bt.export_dataset_tool(
        db_session, data_scope="canonical_owner_all", layout="canonical",
        **BASE, date_from="2026-08-21", date_to="2026-08-21",
    )
    assert result["source_count_used"] >= 1
    assert result["completeness_status"] in (
        "FULL_SOURCE_COVERAGE", "PARTIAL_SOURCE_COVERAGE"
    )
    assert result["boundary_semantics"] == "inclusive/inclusive"

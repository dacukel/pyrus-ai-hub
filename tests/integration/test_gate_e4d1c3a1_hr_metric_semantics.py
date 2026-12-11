"""GATE E.4D.1C.3A.1: одно имя счётчика — одно определение.

ЧТО ЗДЕСЬ ЗАЩИЩАЕТСЯ. Поле unique_employee_entity_count означало 476 в
контракте численности и 862 в реестре. Оба числа верны по-своему, и именно
поэтому противоречие было опасным: владелец, читающий два ответа подряд,
получал два «количества сотрудников», и ни одно из них не было
численностью.

Числа 862, 495 и 484 звучали в отчётах рядом со словом «сотрудников».
Тесты ниже существуют, чтобы ни одно из них не могло так называться снова.
"""

from __future__ import annotations

import io

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from app.services.canonical import hr_master, hr_metrics, hr_workbook

# --------------------------------------------------------------------------
# Раздел 1: разные величины — разные имена
# --------------------------------------------------------------------------


def test_register_rows_are_not_unique_people(db_session: Session) -> None:
    """Строк реестра больше, чем различимых людей, и это разные поля."""
    r = hr_master.employee_register(db_session)
    assert r["employee_register_row_count"] >= r["confirmed_unique_employee_count"]
    assert (r["confirmed_unique_employee_count"]
            + r["probable_identity_count"] == r["employee_register_row_count"])
    # Имя, которое раньше значило и то и другое, теперь значит одно.
    assert r["unique_employee_entity_count"] == r["confirmed_unique_employee_count"]


def test_unique_employee_metric_means_the_same_in_both_tools(
    db_session: Session
) -> None:
    """Главная проверка гейта: одно имя — одно число в любом инструменте."""
    reg = hr_master.employee_register(db_session)
    hc = hr_master.headcount_truth(db_session)
    assert reg["unique_employee_entity_count"] == hc["unique_employee_entity_count"]
    assert (reg["confirmed_unique_employee_count"]
            == hc["confirmed_unique_employee_count"])
    assert reg["employee_observation_count"] == hc["employee_observation_count"]
    assert (reg["duplicate_employee_card_count"]
            == hc["duplicate_employee_card_count"])


def test_probable_observation_never_becomes_confirmed_person(
    db_session: Session
) -> None:
    """Склейка по ФИО не превращается в подтверждённого человека."""
    r = hr_master.employee_register(db_session)
    for row in r["rows"]:
        if row["identity_confidence"] != hr_master.CONFIRMED:
            assert row["row_semantics"] != hr_metrics.ROW_CONFIRMED
            assert row["identity_match_method"] not in hr_master.CONFIRMING_METHODS
    confirmed_rows = sum(
        1 for row in r["rows"] if row["row_semantics"] == hr_metrics.ROW_CONFIRMED)
    assert confirmed_rows == r["confirmed_unique_employee_count"]


def test_probable_cluster_count_is_smaller_than_observations(
    db_session: Session
) -> None:
    """Кластер — это место, где ФИО реально что-то склеило.

    Большинство вероятных строк — одиночные наблюдения, они ничего не
    склеили и ошибкой слияния быть не могут. Смешивать их с настоящими
    кластерами значит преувеличивать риск.
    """
    r = hr_master.employee_register(db_session)
    assert r["probable_identity_cluster_count"] <= r["probable_identity_count"]
    assert r["probable_identity_observation_count"] >= r["probable_identity_count"]


def test_every_metric_carries_its_definition(db_session: Session) -> None:
    """Раздел 3: число без определения владельцу не выдаётся."""
    r = hr_master.employee_register(db_session)
    defs = r["metric_definitions"]
    assert defs
    for m in defs:
        for key in ("metric_name", "value", "definition", "unit",
                    "deduplication_basis", "confidence_class", "as_of"):
            assert key in m, f"{m.get('metric_name')}: нет поля {key}"
        assert len(m["definition"]) > 40
    names = {m["metric_name"] for m in defs}
    assert "confirmed_unique_employee_count" in names
    assert "employee_register_row_count" in names


def test_counts_that_are_never_headcount_are_marked(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    by_name = {m["metric_name"]: m for m in r["metric_definitions"]}
    for name in hr_metrics.FORBIDDEN_AS_HEADCOUNT:
        if name in by_name:
            assert by_name[name]["limitations"], f"{name} без ограничения"
            assert "численност" in by_name[name]["limitations"]


# --------------------------------------------------------------------------
# Раздел 2: численность
# --------------------------------------------------------------------------


def test_862_is_not_headcount(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    assert r["confirmed_active_headcount"] is None
    assert r["headcount_status"] == hr_master.NOT_DERIVABLE
    assert r["employee_register_row_count"] != r["confirmed_active_headcount"]
    assert "не численность" in r["headcount_warning"]


def test_495_is_not_headcount(db_session: Session) -> None:
    h = hr_master.headcount_truth(db_session)
    assert h["employee_card_task_count"] >= h["card_entity_count"]
    assert h["confirmed_active_headcount"] is None
    # Задач-карточек больше, чем людей: разница — дубли.
    assert (h["employee_card_task_count"] - h["card_entity_count"]
            == h["duplicate_employee_card_count"])


def test_484_stays_a_user_estimate(db_session: Session) -> None:
    h = hr_master.headcount_truth(db_session)
    assert h["estimate_classification"] == hr_master.USER_ESTIMATE
    assert h["confirmed_active_headcount"] is None
    spec = hr_metrics.METRIC_DEFINITIONS["user_defined_arithmetic_estimate"]
    assert spec["confidence_class"] == hr_metrics.USER_ESTIMATE
    assert "не является численностью" in spec["definition"].lower()


def test_active_headcount_null_while_no_employment_status(
    db_session: Session
) -> None:
    """Состояния занятости в Pyrus нет — значит численность не выводится."""
    h = hr_master.headcount_truth(db_session)
    assert h["confirmed_active_headcount"] is None
    assert h["headcount_status"] == hr_master.NOT_DERIVABLE
    assert h["probable_active_upper_bound"] is not None
    assert h["probable_active_upper_bound"] >= 0
    r = hr_master.employee_register(db_session)
    for row in r["rows"][:20]:
        assert row["employment_status"] == hr_master.UNKNOWN


# --------------------------------------------------------------------------
# Раздел 4: книга
# --------------------------------------------------------------------------


def test_workbook_row_semantics_column_is_present(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    h = hr_master.headcount_truth(db_session)
    wb = load_workbook(io.BytesIO(hr_workbook.render_hr_workbook(r, h, [])))
    ws = wb[hr_workbook.SHEET_EMPLOYEES]
    header = [c.value for c in ws[1]]
    assert header[0] == "Чем является строка", (
        "колонка семантики обязана быть первой: от неё зависит смысл строки")
    col = header.index("Чем является строка") + 1
    values = {ws.cell(row, col).value for row in range(2, ws.max_row + 1)}
    assert values
    assert values <= set(hr_metrics.ROW_SEMANTICS_VALUES)


def test_workbook_coverage_sheet_lists_all_counters(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    h = hr_master.headcount_truth(db_session)
    wb = load_workbook(io.BytesIO(hr_workbook.render_hr_workbook(r, h, [])))
    ws = wb[hr_workbook.SHEET_COVERAGE]
    labels = {ws.cell(row, 1).value for row in range(1, ws.max_row + 1)}
    for need in ("employee_register_row_count", "confirmed_unique_employee_count",
                 "probable_identity_observation_count",
                 "duplicate_employee_card_count", "unresolved_identity_count",
                 "headcount_status"):
        assert need in labels, f"на листе «Покрытие» нет {need}"


def test_workbook_warns_against_counting_rows(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    h = hr_master.headcount_truth(db_session)
    wb = load_workbook(io.BytesIO(hr_workbook.render_hr_workbook(r, h, [])))
    ws = wb[hr_workbook.SHEET_PROVENANCE]
    text = "\n".join(
        str(ws.cell(row, c).value)
        for row in range(1, ws.max_row + 1) for c in (1, 2)
        if ws.cell(row, c).value
    )
    assert "НЕ является количеством сотрудников" in text


def test_row_semantics_totals_match_row_count(db_session: Session) -> None:
    r = hr_master.employee_register(db_session)
    counts = r["row_semantics_counts"]
    assert sum(counts.values()) == r["employee_register_row_count"]
    assert counts[hr_metrics.ROW_CONFIRMED] == r["confirmed_unique_employee_count"]
    from collections import Counter

    actual = Counter(row["row_semantics"] for row in r["rows"])
    for key, value in counts.items():
        assert actual.get(key, 0) == value, f"{key}: заявлено {value}, в строках {actual.get(key, 0)}"


# --------------------------------------------------------------------------
# Раздел 5/6: регрессии
# --------------------------------------------------------------------------


def test_raw_layouts_unaffected_by_hr_change(db_session: Session) -> None:
    """Правка кадровых метрик не должна менять набор сырых строк."""
    from app.services.canonical import raw_export

    long_p = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_LONG,
        form_ids=[hr_master.FORM_EMPLOYEE_CARD], include_archived=True, limit=10)
    wide_p = raw_export.build_raw_export(
        db_session, layout=raw_export.LAYOUT_RAW_WIDE,
        form_ids=[hr_master.FORM_EMPLOYEE_CARD], include_archived=True, limit=10)
    assert long_p["row_count"] > 0
    assert wide_p["row_count"] > 0
    # Одни и те же задачи в обеих раскладках.
    assert ({r["task_id"] for r in long_p["rows"]}
            == {r["task_id"] for r in wide_p["wide"]["rows"]})


def test_financial_equality_unaffected(db_session: Session) -> None:
    from app.integrations.mcp_v2 import business_tools as bt

    window = {"date_from": "2026-08-21", "date_to": "2026-08-21"}
    register = bt.get_payment_register_tool(
        db_session, date_axis="payment_date", role="owner", limit=1000, **window)
    export = bt.export_dataset_tool(
        db_session, domain="financial", format="json", role="owner",
        limit=1000, **window)
    assert register["task_ids_hash"] == export["task_ids_hash"]
    assert register["totals_by_currency"] == export["totals_by_currency"]


def test_metric_names_are_stable_contract() -> None:
    """Имена счётчиков — часть контракта: переименование ломает читателя."""
    expected = {
        "employee_register_row_count", "employee_observation_count",
        "confirmed_unique_employee_count", "probable_identity_observation_count",
        "probable_identity_cluster_count", "duplicate_employee_card_count",
        "unresolved_identity_count", "unique_employee_entity_count",
        "confirmed_active_headcount", "probable_active_upper_bound",
        "user_defined_arithmetic_estimate",
    }
    assert expected == set(hr_metrics.METRIC_DEFINITIONS)
    for name, spec in hr_metrics.METRIC_DEFINITIONS.items():
        assert spec["confidence_class"] in (
            hr_metrics.CONFIRMED, hr_metrics.PROBABLE, hr_metrics.UNRESOLVED,
            hr_metrics.NOT_DERIVABLE, hr_metrics.USER_ESTIMATE, "MIXED", "RAW",
        ), f"{name}: неизвестный класс доказательности"

def test_hr_export_path_exposes_the_same_metric_names(db_session: Session) -> None:
    """Выгрузка обязана отдавать те же имена, что и сервис.

    Прежние тесты проверяли только hr_master.employee_register напрямую, а
    ветка export_dataset ссылалась на удалённое имя unique_employee_count и
    падала с KeyError. Владелец получил бы «Error executing tool», а не
    файл; поймано живой приёмкой, поэтому проверка идёт через сам
    инструмент.
    """
    from app.integrations.mcp_v2 import business_tools as bt

    result = bt.export_dataset_tool(
        db_session, domain="hr", layout="employee_register", format="json",
        role="owner", limit=3)
    assert "error" not in result, result.get("error")
    reg = hr_master.employee_register(db_session)
    for name in ("employee_register_row_count", "employee_observation_count",
                 "confirmed_unique_employee_count", "unique_employee_entity_count",
                 "duplicate_employee_card_count", "unresolved_identity_count"):
        assert name in result, f"выгрузка не отдаёт {name}"
        assert result[name] == reg[name], f"{name}: расходится с сервисом"
    assert result["row_semantics_counts"] == reg["row_semantics_counts"]
    assert result["metric_definitions"]
    for row in result.get("rows") or []:
        assert row["row_semantics"] in hr_metrics.ROW_SEMANTICS_VALUES

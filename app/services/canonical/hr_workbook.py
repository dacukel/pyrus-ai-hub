"""GATE E.4D.1C.3, раздел 14: книга кадрового реестра.

ПОЧЕМУ ПЯТЬ ЛИСТОВ. Реестр из одних ФИО невозможно проверить: по нему не
видно, откуда взято каждое поле, насколько оно заполнено, где личность
сопоставлена лишь вероятно и какие источники в выгрузку не попали. Ровно
так и выглядит красивый список, который потом превращают в официальный
документ.

  Сотрудники     — сам реестр;
  Провенанс      — из какой формы и какого поля взято каждое понятие;
  Покрытие       — насколько заполнено каждое поле, числом;
  Неоднозначности— строки, где личность сопоставлена по ФИО, дубли карточек,
                   несопоставленные увольнения;
  Источники      — какие кадровые формы участвовали и что с их доступом.

ЧЕГО В КНИГЕ НЕТ. Колонки «численность» с одним числом. Численность не
выводится из Pyrus, и лист с ней создавал бы ровно ту иллюзию, ради
устранения которой этот гейт и делался.
"""

from __future__ import annotations

import datetime
import io
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from app.services.canonical import hr_metrics

SHEET_EMPLOYEES = "Сотрудники"
SHEET_PROVENANCE = "Провенанс"
SHEET_COVERAGE = "Покрытие"
SHEET_AMBIGUITY = "Неоднозначности"
SHEET_SOURCES = "Источники"

SHEET_ORDER = (
    SHEET_EMPLOYEES, SHEET_PROVENANCE, SHEET_COVERAGE,
    SHEET_AMBIGUITY, SHEET_SOURCES,
)

EMPLOYEE_COLUMNS = (
    # GATE E.4D.1C.3A.1, раздел 4: первой колонкой, потому что от неё
    # зависит смысл всей строки. Считать строки и называть результат
    # числом сотрудников нельзя.
    ("Чем является строка", "row_semantics"),
    ("ФИО", "full_name"),
    ("Должность", "position"),
    ("Юрлицо", "legal_entity"),
    ("Подразделение", "department"),
    ("Объект", "site_object"),
    ("Дата приёма", "hire_date"),
    ("Дата увольнения", "termination_date"),
    ("Причина увольнения", "termination_reason"),
    ("Статус занятости", "employment_status"),
    ("Причина по статусу", "employment_status_reason"),
    ("Оклад", "salary"),
    ("Причина по окладу", "salary_reason"),
    ("Сырое значение «Ставка»", "rate_raw_value"),
    ("Уверенность личности", "identity_confidence"),
    ("Метод сопоставления", "identity_match_method"),
    ("Задач-источников", "evidence_count"),
    ("Ссылки Pyrus", "pyrus_urls"),
)


def _cell(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, list | tuple):
        return ", ".join(str(x) for x in v)[:500]
    if isinstance(v, datetime.datetime | datetime.date):
        return v
    if isinstance(v, int | float | bool):
        return v
    return str(v)


def _table(ws: Any, headers: list[str], rows: list[list[Any]]) -> None:
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r in rows:
        ws.append([_cell(v) for v in r])
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(len(str(h)) + 4, 14), 46)
    if rows:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"


def render_hr_workbook(
    register: dict[str, Any],
    headcount: dict[str, Any],
    hr_sources: list[dict[str, Any]],
) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)

    # --- 1. Сотрудники -----------------------------------------------------
    ws = wb.create_sheet(SHEET_EMPLOYEES)
    _table(ws, [h for h, _ in EMPLOYEE_COLUMNS],
           [[r.get(k) for _h, k in EMPLOYEE_COLUMNS] for r in register["rows"]])

    # --- 2. Провенанс ------------------------------------------------------
    ws = wb.create_sheet(SHEET_PROVENANCE)
    prov: list[list[Any]] = [
        ["contract_version", register["contract_version"]],
        ["as_of", register["as_of"]],
        ["строк реестра", register["row_count"]],
        ["ПРЕДУПРЕЖДЕНИЕ", (
            "Число строк этого файла НЕ является количеством сотрудников. "
            "Строка — либо подтверждённый человек, либо наблюдение, "
            "опознанное только по ФИО: см. колонку «Чем является строка». "
            "Количество различимых людей — confirmed_unique_employee_count.")],
        ["", ""],
        ["ПОНЯТИЕ", "ОТКУДА ВЗЯТО"],
    ]
    prov += [[k, v] for k, v in (register.get("field_provenance") or {}).items()]
    prov += [
        ["", ""],
        ["ЧИСЛЕННОСТЬ", ""],
        ["headcount_status", headcount["headcount_status"]],
        ["confirmed_active_headcount", headcount["confirmed_active_headcount"]],
        ["probable_active_upper_bound", headcount["probable_active_upper_bound"]],
        ["user_defined_arithmetic_estimate", headcount["user_defined_arithmetic_estimate"]],
        ["классификация оценки", headcount["estimate_classification"]],
        ["почему разность неверна", headcount["why_naive_arithmetic_is_wrong"]],
        ["причина", headcount["headcount_reason"]],
    ]
    _table(ws, ["Параметр", "Значение"], prov)

    # --- 3. Покрытие -------------------------------------------------------
    ws = wb.create_sheet(SHEET_COVERAGE)
    rows: list[list[Any]] = [["СЧЁТЧИКИ", "", "", ""]]
    for m in register.get("metric_definitions") or []:
        rows.append([
            m["metric_name"], m["value"], m["confidence_class"],
            m["definition"],
        ])
    rows.append(["headcount_status", register.get("headcount_status"), "",
                 register.get("headcount_warning")])
    rows.append(["", "", "", ""])
    rows.append(["ЗАПОЛНЕННОСТЬ ПОЛЕЙ", "", "", ""])
    cov = register.get("coverage_percent") or {}
    for k, v in cov.items():
        rows.append([k, v, "%",
                     register.get("salary_status") if k.startswith("salary") else ""])
    rows.append(["", "", "", ""])
    rows.append(["ЗАРПЛАТА", register.get("salary_status"), "",
                 register.get("salary_detail")])
    _table(ws, ["Показатель", "Значение", "Класс/единица", "Что это значит"], rows)

    # --- 4. Неоднозначности ------------------------------------------------
    ws = wb.create_sheet(SHEET_AMBIGUITY)
    amb: list[list[Any]] = []
    for r in register["rows"]:
        # Сравниваем по семантике строки, а не по уверенности: колонка
        # семантики и есть то, что читает владелец.
        if r.get("row_semantics") != hr_metrics.ROW_CONFIRMED:
            amb.append([
                r.get("full_name"), r.get("identity_confidence"),
                r.get("identity_match_method"),
                "личность сопоставлена без надёжного идентификатора "
                "(нет person_id, СНИЛС и ИНН); однофамильцы и повторный приём "
                "неразличимы",
                ", ".join(str(x) for x in (r.get("source_task_ids") or [])),
            ])
    amb.append([
        "— дубли карточек —", headcount["duplicate_card_count"], "",
        "карточек больше, чем уникальных людей: одна и та же личность заведена "
        "повторно", "",
    ])
    amb.append([
        "— увольнения без карточки —", headcount["unmatched_termination_count"], "",
        "задача увольнения не сопоставлена ни с одной карточкой сотрудника", "",
    ])
    amb.append([
        "— увольнения будущей датой —", headcount["future_termination_count"], "",
        "дата увольнения позже сегодняшнего дня: человек ещё работает", "",
    ])
    _table(ws, ["Кто/что", "Значение", "Метод", "Почему это неоднозначность",
                "Задачи"], amb)

    # --- 5. Источники ------------------------------------------------------
    ws = wb.create_sheet(SHEET_SOURCES)
    _table(ws, ["form_id", "source_id", "Форма", "Задач", "Снимок шаблона",
                "Маппингов", "Governance", "Доступ"],
           [[s.get("form_id"), s.get("source_id"), s.get("name"), s.get("задач"),
             "да" if s.get("снимок") else "нет", s.get("маппингов"),
             s.get("governance_status"), s.get("access_status", "")]
            for s in hr_sources])

    assert [w.title for w in wb.worksheets] == list(SHEET_ORDER), (
        "порядок листов кадровой книги зафиксирован разделом 14"
    )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

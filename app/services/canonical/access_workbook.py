"""GATE E.4D.1C.3A, разделы 10/11: книга решений по недоступным источникам.

ЗАЧЕМ ФАЙЛ, А НЕ ОТВЕТ В ЧАТЕ. По 39 формам владельцу предстоит принять
39 решений: вернуть доступ, вывести из эксплуатации или разобраться. Такое
решение принимают не по ответу в переписке, а по таблице, где рядом с
каждой формой стоит, сколько за ней задач, когда была последняя правка и
почему рекомендация именно такая.

ЧЕГО ЗДЕСЬ НЕТ. Колонки «отключить». Ни одна форма не помечается
выведенной из эксплуатации автоматически: отличить «доступ забрали» от
«форму закрыли» снаружи невозможно, и ошибка в эту сторону молча стирает
исторические данные, по которым владелец потом задаёт вопросы.

ПОЧЕМУ ПОЛНОТА — PARTIAL. Пока хотя бы одна форма недоступна, ответ «я
проанализировал все данные компании» неверен. Лист «Покрытие» держит это
утверждение вместе с числами, на которых оно основано.
"""

from __future__ import annotations

import datetime
import io
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

PARTIAL_SOURCE_ACCESS = "PARTIAL_SOURCE_ACCESS"
FULL = "FULL"

SHEET_SOURCES = "Источники"
SHEET_RECOMMENDATIONS = "Рекомендации"
SHEET_COVERAGE = "Покрытие"
SHEET_PROVENANCE = "Провенанс"
SHEET_ORDER = (SHEET_SOURCES, SHEET_RECOMMENDATIONS, SHEET_COVERAGE, SHEET_PROVENANCE)

SOURCE_COLUMNS = (
    ("form_id", "form_id"),
    ("source_id", "source_id"),
    ("Форма", "source_name"),
    ("Governance", "governance_status"),
    ("Последний раз видна", "last_visible_at"),
    ("Последняя успешная синхронизация", "last_successful_sync_at"),
    ("Последний отказ доступа", "last_access_denied_at"),
    ("Отказов за неделю", "consecutive_access_denied_count"),
    ("Задач всего", "historical_task_count"),
    ("Задач не в архиве", "active_task_count"),
    ("Последняя правка задачи", "last_task_modified_at"),
    ("Свежесть", "freshness_status"),
    ("Статус доступа", "current_access_status"),
    ("Рекомендация", "owner_recommendation"),
    ("Основание рекомендации", "business_relevance_evidence"),
    ("Решение владельца", "owner_decision"),
    ("Статус решения", "decision_status"),
)

_RECOMMENDATION_EXPLANATION = {
    "RESTORE_ACCESS_RECOMMENDED": (
        "за формой есть незакрытые задачи или недавняя правка — данные живые, "
        "и их заморозка искажает ответы о текущем состоянии"
    ),
    "RETIRE_RECOMMENDED": (
        "за формой нет задач либо она помечена дублем или заменённой — "
        "восстановление доступа ничего не добавит"
    ),
    "NEEDS_BUSINESS_REVIEW": (
        "задачи есть, но все в архиве и давно не менялись: технически "
        "решить нельзя, нужен ответ бизнеса о судьбе процесса"
    ),
}


def _cell(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, list | tuple):
        return ", ".join(str(x) for x in v)[:500]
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
        ws.column_dimensions[get_column_letter(i)].width = min(
            max(len(str(h)) + 3, 15), 48)
    if rows:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"


def completeness_contract(report: dict[str, Any]) -> dict[str, Any]:
    """Раздел 11: что именно нельзя утверждать и почему."""
    lost = report.get("sources") or []
    domains = sorted({
        str(s.get("governance_status") or "—") for s in lost
    })
    last_known = max(
        (s.get("last_task_modified_at") or "" for s in lost), default=""
    ) or None
    return {
        "company_data_completeness": (
            PARTIAL_SOURCE_ACCESS if lost else FULL
        ),
        "source_count_total": report.get("form_source_total"),
        "source_count_access_ready": report.get("access_ready_count"),
        "source_count_access_lost": report.get("access_lost_count"),
        "access_lost_active_count": report.get("access_lost_with_active_tasks"),
        "stale_source_count": len(lost),
        "affected_governance_statuses": domains,
        "historical_tasks_behind_lost_sources": report.get(
            "historical_tasks_behind_lost_sources"),
        "last_known_as_of": last_known,
        "limitations": (
            "Утверждение «проанализированы все данные компании» неверно: "
            f"{len(lost)} форм не видны учётной записи Hub. Их исторические "
            "данные доступны поиску, помечены STALE_SOURCE_DATA и исключены "
            "из выводов о текущем состоянии."
        ) if lost else None,
    }


def render_access_workbook(report: dict[str, Any]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    sources = report.get("sources") or []

    # --- 1. Источники ------------------------------------------------------
    ws = wb.create_sheet(SHEET_SOURCES)
    rows: list[list[Any]] = []
    for s in sorted(sources, key=lambda x: -(x.get("historical_task_count") or 0)):
        row: list[Any] = []
        for _title, key in SOURCE_COLUMNS:
            if key == "owner_decision":
                # Колонка для владельца: заполняется человеком, не системой.
                row.append(None)
            elif key == "decision_status":
                row.append("PENDING_OWNER_DECISION")
            else:
                row.append(s.get(key))
        rows.append(row)
    _table(ws, [t for t, _ in SOURCE_COLUMNS], rows)

    # --- 2. Рекомендации ---------------------------------------------------
    ws = wb.create_sheet(SHEET_RECOMMENDATIONS)
    by_reco: dict[str, list[dict[str, Any]]] = {}
    for s in sources:
        by_reco.setdefault(str(s.get("owner_recommendation")), []).append(s)
    reco_rows = []
    for reco, items in sorted(by_reco.items(), key=lambda kv: -len(kv[1])):
        reco_rows.append([
            reco, len(items),
            sum(i.get("historical_task_count") or 0 for i in items),
            sum(i.get("active_task_count") or 0 for i in items),
            _RECOMMENDATION_EXPLANATION.get(reco, ""),
            ", ".join(str(i.get("form_id")) for i in items)[:400],
        ])
    _table(ws, ["Рекомендация", "Форм", "Задач всего", "Задач не в архиве",
                "Почему именно так", "form_id"], reco_rows)

    # --- 3. Покрытие -------------------------------------------------------
    ws = wb.create_sheet(SHEET_COVERAGE)
    contract = completeness_contract(report)
    _table(ws, ["Параметр", "Значение"],
           [[k, v] for k, v in contract.items()])

    # --- 4. Провенанс ------------------------------------------------------
    ws = wb.create_sheet(SHEET_PROVENANCE)
    prov = [[k, v] for k, v in report.items() if not isinstance(v, list | dict)]
    prov.append(["", ""])
    prov.append(["ЧЕГО ЭТОТ ФАЙЛ НЕ ДЕЛАЕТ", (
        "Не изменяет доступы Pyrus и не помечает ни одну форму выведенной "
        "из эксплуатации. Колонка «Решение владельца» заполняется человеком.")])
    prov.append(["ПОЧЕМУ ДАННЫЕ СОХРАНЕНЫ", (
        "Исторические задачи недоступных форм остаются в Hub и доступны "
        "поиску: вопрос владельца о прошлом не должен упираться в то, что "
        "форму перестали показывать сегодня.")])
    _table(ws, ["Параметр", "Значение"], prov)

    assert [w.title for w in wb.worksheets] == list(SHEET_ORDER)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_access_export(report: dict[str, Any]) -> dict[str, Any]:
    contract = completeness_contract(report)
    return {
        "generated_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "sheet_names": list(SHEET_ORDER),
        "access_lost_count": report.get("access_lost_count"),
        "access_lost_with_active_tasks": report.get("access_lost_with_active_tasks"),
        "by_owner_recommendation": report.get("by_owner_recommendation"),
        **contract,
    }

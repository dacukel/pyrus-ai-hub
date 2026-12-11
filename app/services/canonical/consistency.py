"""release candidate 2, раздел 1: сверка raw и canonical по каждому платёжному полю.

ЧТО ПРОПУСТИЛ ПРЕДЫДУЩИЙ КОНТРОЛЬ. Он сравнивал витрину с датой изменения
задачи в Pyrus. #7000000001 показал дыру в этом правиле: задача не менялась
с 08:39, витрина payment_facts построена в 08:55 и выглядела свежей, а
financial_facts пересобрались в 16:10 и платёжных полей там уже нет.
Витрина отстала не от задачи, а от слоя разобранных полей — такое
отставание прежним детектором не ловилось вовсе.

Отсюда правило: свежесть считается по обоим основаниям — и по задаче, и по
слою, из которого витрина строится.

ОЧИЩЕННОЕ ПОЛЕ — НЕ ТО ЖЕ, ЧТО НЕИЗМЕНЁННОЕ. Если значение было и
пропало, отдавать прежнее как текущее нельзя: владелец прочитает «оплачено
02.09, ПП 312» по заявке, где эти поля уже пусты. Но и стереть историю
нельзя — платёж мог действительно быть, а поля очистили по ошибке.
Поэтому ответ разделён на current_value, historical_value и source_event:
текущее состояние, прежнее свидетельство и событие, между ними стоящее.

ЧЕГО ЗДЕСЬ НЕТ. Автоматической правки Pyrus и автоматического выбора
«правильной» стороны. Конфликт называется конфликтом и уходит человеку.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "owner_rc2_consistency_v1"

# --- статусы (раздел 1) ----------------------------------------------------

CONSISTENT = "CONSISTENT"
RAW_NEWER_THAN_CANONICAL = "RAW_NEWER_THAN_CANONICAL"
CANONICAL_NEWER_THAN_RAW = "CANONICAL_NEWER_THAN_RAW"
SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD = (
    "SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD")
CANONICAL_STALE = "CANONICAL_STALE"
UNMAPPED_RAW_FIELD = "UNMAPPED_RAW_FIELD"
SOURCE_VALUE_CONFLICT = "SOURCE_VALUE_CONFLICT"
NOT_APPLICABLE = "NOT_APPLICABLE"

CONSISTENCY_STATUSES = (
    CONSISTENT, RAW_NEWER_THAN_CANONICAL, CANONICAL_NEWER_THAN_RAW,
    SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD, CANONICAL_STALE,
    UNMAPPED_RAW_FIELD, SOURCE_VALUE_CONFLICT, NOT_APPLICABLE,
)

#: Проблемные статусы. Отделены от «всё сошлось» списком, а не условием в
#: коде: перечень попадает в отчёт и в тесты, и добавить сюда статус,
#: забыв про отчётность, невозможно.
CONFLICT_STATUSES = (
    RAW_NEWER_THAN_CANONICAL, CANONICAL_NEWER_THAN_RAW,
    SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD, CANONICAL_STALE,
    SOURCE_VALUE_CONFLICT,
)

#: Поле витрины -> поле разобранного слоя. Пары названы явно: «похожее по
#: имени» уже приводило к ложным выводам, и молчаливое сопоставление здесь
#: недопустимо.
#: (имя поля для владельца, колонка витрины, колонка выборки raw).
#: Третий элемент — synthetic из SQL ниже, а не имя поля в таблице:
#: выводить его конкатенацией значило бы прятать сопоставление от читателя.
FIELD_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("amount", "amount_total", "amount_numeric"),
    ("currency", "currency", "raw_currency"),
    ("payment_date", "payment_date", "raw_payment_date"),
    ("payment_order_number", "payment_order_number", "raw_payment_order_number"),
    ("payment_purpose", "payment_purpose", "raw_payment_purpose"),
    ("counterparty", "counterparty_name", "raw_counterparty_name"),
    ("payer_legal_entity", "payer_legal_entity_name",
     "raw_payer_legal_entity_name"),
    ("budget_item", "expense_category", "raw_budget_item"),
    ("site_object", "site_object", "raw_site_object"),
    ("payment_due_date", "due_date", "raw_payment_due_date"),
)

#: payment_status витрина выводит сама — в разобранном слое его нет.
#: Сравнивать его с raw бессмысленно, но и молчать о нём нельзя: он
#: показывается со статусом NOT_APPLICABLE и своим основанием.
DERIVED_FIELDS = ("payment_status",)

#: Насколько витрина может отставать от слоя полей, оставаясь свежей.
FRESHNESS_TOLERANCE_SECONDS = 60

_ROW_SQL = """
SELECT t.pyrus_task_id,
       t.last_modified_date                      AS raw_task_modified_at,
       pf.updated_at                             AS canonical_built_at,
       pf.amount_total, pf.currency, pf.payment_date, pf.payment_order_number,
       pf.payment_purpose, pf.counterparty_name, pf.payer_legal_entity_name,
       pf.expense_category, pf.site_object, pf.due_date, pf.payment_status,
       ff.raw_updated_at,
       ff.amount_numeric, ff.raw_currency, ff.raw_payment_date,
       ff.raw_payment_order_number, ff.raw_payment_purpose,
       ff.raw_counterparty_name, ff.raw_payer_legal_entity_name,
       ff.raw_budget_item, ff.raw_site_object, ff.raw_payment_due_date
FROM pyrus_tasks t
JOIN payment_facts pf ON pf.task_id = t.id AND pf.payment_sequence = 1
LEFT JOIN LATERAL (
    -- Только те разобранные поля, из которых витрина действительно
    -- построила этот платёж. Сравнивать сумму платежа с максимумом любого
    -- денежного поля задачи нельзя: в задаче лежат ещё НДС, стоимость
    -- договора и размер долга. Первый прогон именно так и «нашёл» 13 808
    -- расхождений, которых нет: 421 455 против 601 455 — это два разных
    -- поля, а не разошедшиеся копии одного.
    SELECT max(f.updated_at)             AS raw_updated_at,
           sum(f.amount_numeric) FILTER (
               WHERE pfc.included_in_total)  AS amount_numeric,
           max(f.currency)               AS raw_currency,
           max(f.payment_date)           AS raw_payment_date,
           max(f.payment_order_number)   AS raw_payment_order_number,
           max(f.payment_purpose)        AS raw_payment_purpose,
           max(c.canonical_name)         AS raw_counterparty_name,
           max(l.canonical_name)         AS raw_payer_legal_entity_name,
           max(f.budget_item)            AS raw_budget_item,
           max(f.site_object)            AS raw_site_object,
           max(f.payment_due_date)       AS raw_payment_due_date
    FROM financial_facts f
    LEFT JOIN counterparties c ON c.id = f.counterparty_id
    LEFT JOIN legal_entities l ON l.id = f.payer_legal_entity_id
    LEFT JOIN payment_fact_components pfc
           ON pfc.financial_fact_id = f.id AND pfc.payment_fact_id = pf.id
    WHERE f.task_id = t.id
) ff ON true
{task_filter}
ORDER BY t.pyrus_task_id
LIMIT :limit
"""


def _norm(value: Any) -> Any:
    """Сводит значение к сравнимому виду.

    Пустая строка и NULL — одно и то же отсутствие. Число сравнивается
    как число: '300000' и Decimal('300000.00') различаются только записью.
    """
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, int | float):
        return round(float(value), 2)
    text_value = str(value).strip()
    if not text_value:
        return None
    try:
        return round(float(text_value.replace(",", ".")), 2)
    except ValueError:
        return text_value.lower()


def _classify(
    *,
    raw_value: Any,
    canonical_value: Any,
    raw_built: datetime.datetime | None,
    canonical_built: datetime.datetime | None,
) -> tuple[str, str]:
    """Статус пары значений и его причина."""
    raw_norm, canon_norm = _norm(raw_value), _norm(canonical_value)

    if raw_norm == canon_norm:
        return CONSISTENT, "значения совпадают"

    lag = None
    if raw_built and canonical_built:
        lag = (raw_built - canonical_built).total_seconds()

    if canon_norm is not None and raw_norm is None:
        # Ключевой случай #7000000001: значение в витрине есть, в источнике
        # его уже нет. Если слой полей пересобран ПОЗЖЕ витрины — поле
        # очистили после сборки, и витрина отдаёт исчезнувшее значение.
        if lag is not None and lag > FRESHNESS_TOLERANCE_SECONDS:
            return (SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD,
                    "поле очищено в источнике после сборки витрины; "
                    "прежнее значение сохранено как историческое, текущим "
                    "не является")
        return (CANONICAL_NEWER_THAN_RAW,
                "витрина содержит значение, которого нет в разобранных "
                "полях; требуется разбор человеком")

    if raw_norm is not None and canon_norm is None:
        return (RAW_NEWER_THAN_CANONICAL,
                "значение уже есть в разобранных полях, витрина его ещё "
                "не построила")

    if lag is not None and lag > FRESHNESS_TOLERANCE_SECONDS:
        return (CANONICAL_STALE,
                f"витрина построена на {int(lag)} с раньше слоя полей и "
                "содержит другое значение")
    return (SOURCE_VALUE_CONFLICT,
            "значения различаются, и ни одно не новее по времени сборки")


def check_payment_consistency(
    db: Session,
    *,
    pyrus_task_ids: list[int] | None = None,
    limit: int = 100000,
) -> dict[str, Any]:
    """Сверяет витрину платежей с разобранными полями по каждому полю."""
    # Условие подставляется, а не отключается приведением NULL к типу
    # массива: такое приведение psycopg отвергает, и запрос падал целиком.
    params: dict[str, Any] = {"limit": limit}
    if pyrus_task_ids:
        params["task_ids"] = [int(x) for x in pyrus_task_ids]
        task_filter = "WHERE t.pyrus_task_id = ANY(:task_ids)"
    else:
        task_filter = ""
    rows = db.execute(
        text(_ROW_SQL.format(task_filter=task_filter)), params
    ).mappings().all()

    tasks: list[dict[str, Any]] = []
    counts: dict[str, int] = dict.fromkeys(CONSISTENCY_STATUSES, 0)
    conflict_tasks: list[int] = []

    for row in rows:
        raw_built = row["raw_updated_at"]
        canonical_built = row["canonical_built_at"]
        fields: list[dict[str, Any]] = []
        task_has_conflict = False

        for label, canon_col, raw_col in FIELD_PAIRS:
            canonical_value = row[canon_col]
            raw_value = row[raw_col]
            status, reason = _classify(
                raw_value=raw_value, canonical_value=canonical_value,
                raw_built=raw_built, canonical_built=canonical_built)
            counts[status] = counts.get(status, 0) + 1
            if status in CONFLICT_STATUSES:
                task_has_conflict = True
            fields.append({
                "field": label,
                "raw_value": _display(raw_value),
                "canonical_value": _display(canonical_value),
                "raw_updated_at": raw_built.isoformat() if raw_built else None,
                "canonical_built_at": (canonical_built.isoformat()
                                       if canonical_built else None),
                "consistency_status": status,
                "reason_code": status,
                "reason": reason,
            })

        for label in DERIVED_FIELDS:
            counts[NOT_APPLICABLE] = counts.get(NOT_APPLICABLE, 0) + 1
            fields.append({
                "field": label,
                "raw_value": None,
                "canonical_value": _display(row[label]),
                "raw_updated_at": raw_built.isoformat() if raw_built else None,
                "canonical_built_at": (canonical_built.isoformat()
                                       if canonical_built else None),
                "consistency_status": NOT_APPLICABLE,
                "reason_code": NOT_APPLICABLE,
                "reason": ("выводится витриной из совокупности признаков; "
                           "отдельного поля-источника не существует"),
            })

        if task_has_conflict:
            conflict_tasks.append(int(row["pyrus_task_id"]))
        tasks.append({
            "pyrus_task_id": int(row["pyrus_task_id"]),
            "raw_task_modified_at": (row["raw_task_modified_at"].isoformat()
                                     if row["raw_task_modified_at"] else None),
            "raw_updated_at": raw_built.isoformat() if raw_built else None,
            "canonical_built_at": (canonical_built.isoformat()
                                   if canonical_built else None),
            "fields": fields,
            "has_conflict": task_has_conflict,
        })

    return {
        "contract_version": CONTRACT_VERSION,
        "raw_canonical_checked_count": len(tasks),
        "raw_canonical_conflict_count": len(conflict_tasks),
        "raw_newer_count": counts.get(RAW_NEWER_THAN_CANONICAL, 0),
        "canonical_newer_count": counts.get(CANONICAL_NEWER_THAN_RAW, 0),
        "cleared_after_canonical_count": counts.get(
            SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD, 0),
        "unresolved_conflict_count": counts.get(SOURCE_VALUE_CONFLICT, 0),
        "canonical_stale_count": counts.get(CANONICAL_STALE, 0),
        "field_status_counts": counts,
        "conflict_task_ids": conflict_tasks[:200],
        "tasks": tasks if pyrus_task_ids else [],
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def _display(value: Any) -> Any:
    if isinstance(value, datetime.datetime | datetime.date):
        return value.isoformat()
    if value is None:
        return None
    return str(value)


#: Как выглядит очистка в записи события. Pyrus не сообщает «поле
#: очищено» отдельным признаком: он присылает новое значение, и оно
#: оказывается пустым.
_CLEARED_MARKERS = ("группа полей без заполненных значений", "")


def _looks_cleared(new_value: Any) -> bool:
    if new_value is None:
        return True
    return str(new_value).strip() in _CLEARED_MARKERS


def payment_state(db: Session, pyrus_task_id: int) -> dict[str, Any]:
    """Текущее состояние, историческое свидетельство и событие между ними.

    Ответ на вопрос владельца по #7000000001: платёж 02.09 с ПП 312 в
    истории был, а текущие поля Pyrus пусты. Обе половины остаются в
    ответе, потому что каждая по отдельности вводит в заблуждение.
    """
    from app.services.canonical import audit_trail

    report = check_payment_consistency(db, pyrus_task_ids=[int(pyrus_task_id)])
    if not report["tasks"]:
        return {"error": "TASK_NOT_IN_HUB", "pyrus_task_id": int(pyrus_task_id)}

    task = report["tasks"][0]
    cleared = [f for f in task["fields"]
               if f["consistency_status"]
               == SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD]

    trail = audit_trail.task_audit_trail(db, int(pyrus_task_id))
    payment_events = [
        e for e in trail["events"]
        if e["event_type"] == audit_trail.FIELD_CHANGED
        and any(marker in (e["field_name"] or "").lower()
                for marker in ("оплат", "платеж", "платёж"))
    ]

    current = {f["field"]: f["raw_value"] for f in task["fields"]}

    # Историческое значение берётся из ЖУРНАЛА, а не из витрины. Витрина
    # по замыслу отражает текущее состояние: как только она догоняет
    # очищенный источник, прежнее значение из неё исчезает — и ответ «в
    # истории платёж был» пропал бы вместе с ним. Журнал событий хранит
    # прежнее значение как факт момента, поэтому переживает пересборку.
    historical: dict[str, Any] = {f["field"]: f["canonical_value"]
                                  for f in cleared}
    cleared_events = [
        e for e in payment_events
        if e["old_value_available"] and e["old_value"]
        and _looks_cleared(e["new_value"])
    ]
    for event in cleared_events:
        historical.setdefault("source_field", event["field_name"])
        historical.setdefault("value_before_clearing", event["old_value"])
        historical.setdefault("cleared_at", event["event_at"])
        historical.setdefault("cleared_by", event["actor_name"])

    return {
        "contract_version": CONTRACT_VERSION,
        "pyrus_task_id": int(pyrus_task_id),
        "current_value": current,
        "historical_value": historical,
        "source_event": payment_events[-1] if payment_events else None,
        "has_cleared_fields": bool(cleared) or bool(cleared_events),
        "cleared_fields": [f["field"] for f in cleared],
        "consistency_status": (SOURCE_FIELD_CLEARED_AFTER_CANONICAL_BUILD
                               if cleared else
                               CANONICAL_NEWER_THAN_RAW if task["has_conflict"]
                               else CONSISTENT),
        "interpretation": (
            "Платёжные поля в Pyrus сейчас пусты, а витрина ещё содержит "
            "прежнее значение. Оно относится к прошлому состоянию задачи и "
            "текущим не является. Выбор между ними — решение человека."
            if cleared else
            "Платёжные поля в Pyrus сейчас пусты. Витрина это уже отражает, "
            "но в истории задачи платёж был: значение и событие очистки "
            "показаны ниже. Отсутствие поля сегодня не доказывает, что "
            "платежа не было."
            if cleared_events else
            "Витрина и разобранные поля согласованы."
        ),
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def stale_against_raw_layer(db: Session, *, limit: int = 5000) -> list[int]:
    """Задачи, чья витрина старше слоя разобранных полей.

    Отдельно от сравнения с датой изменения задачи: #7000000001 не менялся
    вовсе, а витрина всё равно отстала — слой полей пересобрался позже.
    """
    rows = db.execute(text(
        """
        SELECT DISTINCT t.id
        FROM pyrus_tasks t
        JOIN payment_facts pf ON pf.task_id = t.id
        JOIN financial_facts ff ON ff.task_id = t.id
        WHERE ff.updated_at > pf.updated_at + make_interval(secs => :tol)
        ORDER BY t.id
        LIMIT :limit
        """
    ), {"tol": FRESHNESS_TOLERANCE_SECONDS, "limit": limit}).scalars().all()
    return [int(x) for x in rows]

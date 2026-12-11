"""GATE E.4C, разделы 2/3: одна выборка платежей для реестра и выгрузки.

ИНВАРИАНТ. Реестр и выгрузка обязаны совпадать по множеству задач, числу
строк и итогам по валютам. Достигается это не сверкой постфактум, а тем,
что обе витрины берут строки ЗДЕСЬ — из одного canonical_payment_view с
одними условиями. Пока у выгрузки была своя ветка фильтров, расхождение
было не ошибкой реализации, а неизбежностью: два независимых определения
«платежа за 21 августа» рано или поздно разойдутся.

Здесь же строки обогащаются тем, что раздел 5/6/7 требует отдавать явно:
разрешение плательщика по контракту, коды причин пустых полей и денежные
значения в виде точных десятичных строк.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.orm import Session

from app.services.canonical import canonical_payment_view as cpv
from app.services.canonical import export_columns, money, payer_resolution, value_reasons

#: Версия контракта строки. Меняется вместе с составом полей — по ней
#: видно, ту ли форму данных читает потребитель.
ROW_CONTRACT_VERSION = "gate_e4c_payment_row_v1"


def _stable_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def query_fingerprint(query: cpv.PaymentQuery, *, extra: dict[str, Any] | None = None) -> str:
    """Отпечаток ВЫБОРКИ, а не набора аргументов вызова.

    Считается по нормализованным условиям, поэтому реестр и выгрузка с
    одинаковой выборкой дают одинаковый хэш, даже если пришли разными
    инструментами с разными именами параметров. Раньше хэш брался от
    аргументов, и совпадение хэшей ничего не доказывало.
    """
    conditions, params, axis = cpv.build_where(query)
    payload = {
        "conditions": sorted(conditions),
        "params": {k: str(v) for k, v in sorted(params.items())},
        "axis": axis,
        "profile": query.profile,
        "contract": ROW_CONTRACT_VERSION,
    }
    if extra:
        payload["extra"] = extra
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()[:16]


def task_ids_fingerprint(task_ids: list[int]) -> str:
    """Отпечаток множества задач — сравнивается без выгрузки самих ID."""
    ordered = sorted(int(t) for t in task_ids if t is not None)
    return hashlib.sha256(_stable_json(ordered).encode("utf-8")).hexdigest()[:16]


def _approver_fields(row: dict[str, Any]) -> None:
    """Раздел 7: источник согласующего и причина его отсутствия — раздельно.

    Один и тот же код раньше отдавался как approver_source независимо от
    того, есть согласующий или нет. Из-за этого «TASK_TERMINAL» выглядел
    как способ определения согласующего, хотя означает его отсутствие.
    """
    stored = row.get("approver_source")
    if row.get("current_approver"):
        row["approver_source"] = stored or "WORKFLOW_APPROVALS"
        row["approver_reason"] = None
    else:
        row["approver_source"] = None
        row["approver_reason"] = stored or "APPROVER_NOT_DETERMINED"


def enrich_rows(db: Session, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Достраивает строки витрины до контракта разделов 5/6/7/8."""
    index = payer_resolution.load_entity_index(db)
    entity_by_id: dict[int, dict[str, Any]] = {}
    for entities in index.values():
        for entity in entities:
            entity_by_id[int(entity["id"])] = entity

    enriched: list[dict[str, Any]] = []
    for raw_row in rows:
        row = dict(raw_row)

        resolution = payer_resolution.resolve_payer(
            row.get("payer_legal_entity_raw"),
            stored_entity_id=row.get("payer_legal_entity_id"),
            index=index,
            entity_by_id=entity_by_id,
        )
        row.update(resolution.as_columns())

        value_reasons.annotate_payment_row(row)
        _approver_fields(row)

        # Деньги остаются Decimal, округлённым до копеек. Строкой они
        # становятся ТОЛЬКО при сериализации в JSON/CSV (serialize_row):
        # в XLSX ячейка обязана быть числом, иначе Excel не просуммирует
        # колонку, а раздел 11 требует именно числовые ячейки.
        for column in export_columns.MONEY_COLUMNS:
            key = export_columns.ALL_COLUMNS.get(column, column)
            if key in row:
                row[key] = money.quantize_money(row[key])

        enriched.append(row)
    return enriched


def serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    """JSON-представление строки: деньги строками, даты — ISO."""
    import datetime as _dt
    from decimal import Decimal as _Decimal

    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, _Decimal):
            out[key] = money.money_str(value)
        elif isinstance(value, _dt.datetime | _dt.date):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out


def enrich_for_export(row: dict[str, Any]) -> dict[str, Any]:
    """Достраивает строку до контракта листа «Канонические данные».

    GATE E.4D.1C, разделы 11/12/13. Три перегруженных понятия старой книги
    разделяются здесь, и ни одно значение не выдумывается: если источника
    для поля в Pyrus нет, оно остаётся пустым С КОДОМ ПРИЧИНЫ, а не
    заполняется похожим.
    """
    from app.services.canonical import export_profiles as _profiles

    # --- инициатор: человек и роль это разные поля (раздел 12) ------------
    #
    # Старая книга в этой колонке содержала то роль («Руководитель
    # транспортного отдела»), то человека. Сравнивать их как одно поле
    # нельзя — расхождение там мнимое.
    initiator_raw = row.get("initiator")
    row["initiator_raw"] = initiator_raw
    row["initiator_person"] = initiator_raw
    row["initiator_person_id"] = None
    row["initiator_role"] = None
    row["initiator_source"] = "task_facts.requester_raw" if initiator_raw else None
    row["initiator_confidence"] = "high" if initiator_raw else None
    row["initiator_display"] = initiator_raw
    if not initiator_raw:
        row["initiator_reason"] = "INITIATOR_NOT_IN_TASK_FACTS"

    # --- бюджет и регулярность: одна колонка книги, два поля (раздел 11) --
    legacy_budget = row.get("expense_category")
    row["legacy_budget_raw"] = legacy_budget
    budget, regularity = _profiles.split_budget_and_regularity(legacy_budget)
    row["budget_status_raw"] = legacy_budget if budget else None
    row["budget_status"] = budget
    row["payment_regularity_raw"] = legacy_budget if regularity else None
    row["payment_regularity"] = regularity

    # --- этап: номер и текст это разные вещи (раздел 13) ------------------
    step_number = row.get("current_step_number") or row.get("current_step")
    step_name = row.get("current_step_name")
    legacy_stage = " ".join(
        str(x) for x in (step_number, step_name) if x not in (None, "")
    ) or None
    row["legacy_stage_raw"] = legacy_stage
    row["current_step_number"] = step_number
    # Название шага заполняется ТОЛЬКО настоящим названием. Номер, названный
    # словом «Шаг 5», названием не является.
    if not step_name:
        row["current_step_name"] = None
        row["current_step_name_source"] = None
        row["current_step_name_reason"] = "STEP_NAME_NOT_AVAILABLE"

    # --- согласующий: текущий и согласовавший это не одно и то же --------
    row["legacy_approver_raw"] = row.get("current_approver")
    row["last_approved_by"] = None
    if not row.get("current_approver"):
        row["current_approver_reason"] = row.get("approver_reason")

    # --- контрагент -------------------------------------------------------
    row["counterparty_raw"] = row.get("counterparty")
    row["counterparty_display_name"] = row.get("counterparty")
    row["counterparty_confidence"] = None

    # --- поля, которых в Pyrus нет вовсе (раздел 10) ----------------------
    for column, reason in _profiles.KNOWN_EMPTY_COLUMNS.items():
        row[column] = None
        row[f"{column}_reason"] = reason

    row["payment_due_date"] = row.get("due_date")
    row["document_number"] = row.get("contract_number")
    return row


def fetch_payment_rows(
    db: Session,
    query: cpv.PaymentQuery,
    *,
    role: str | None = None,
    external_identity_id: int | None = None,
) -> dict[str, Any]:
    """Единая выборка платежей: строки, итоги, отпечатки, ось дат."""
    cpv.apply_role_scope(db, query, role, external_identity_id)
    rows, axis = cpv.fetch_rows(db, query)
    enriched = [enrich_for_export(r) for r in enrich_rows(db, rows)]

    task_ids = [int(r["task_id"]) for r in enriched if r.get("task_id") is not None]
    totals = money.totals_by_currency(enriched, amount_key="amount", currency_key="currency")

    return {
        "rows": enriched,
        "row_count": len(enriched),
        "task_ids": task_ids,
        "task_ids_hash": task_ids_fingerprint(task_ids),
        "totals_by_currency": totals,
        "date_axis_used": axis,
        "requested_date_axis": query.requested_date_axis or axis,
        "query_hash": query_fingerprint(query),
        "profile": query.profile,
        "row_contract_version": ROW_CONTRACT_VERSION,
        "metric_version": cpv.METRIC_VERSION,
        "scope": "PYRUS_ONLY",
    }


def payer_contract_violations(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Строки, нарушающие инвариант плательщика (раздел 5).

    Возвращает список, а не bool: при провале нужно показать конкретные
    задачи, а не сообщить, что «что-то не так».
    """
    violations: list[dict[str, Any]] = []
    for row in rows:
        resolution = payer_resolution.PayerResolution(
            raw=row.get("payer_legal_entity_raw"),
            display_name=row.get("payer_legal_entity_display_name"),
            normalized_key=row.get("payer_legal_entity_normalized_key"),
            entity_id=row.get("payer_legal_entity_id"),
            candidate_entity_ids=row.get("payer_candidate_entity_ids") or [],
            match_method=row.get("payer_match_method") or payer_resolution.METHOD_UNRESOLVED,
            confidence=row.get("payer_confidence"),
            reason=row.get("payer_reason"),
        )
        problems = payer_resolution.check_invariants(resolution)
        if problems:
            violations.append({"task_id": row.get("task_id"), "problems": problems})
    return violations

"""GATE E.4C, раздел 4: контракт колонок владельческой выгрузки.

Имена здесь — те, которыми владелец описывает выгрузку словами, а не
внутренние имена SQL. Реестр отдельный, потому что источник строк у
выгрузки теперь канонический (canonical_payment_view), а не schema
registry dataset_builder: проекция обязана быть описана там же, где
проверяется.

ПРАВИЛА ПРОВЕРКИ (раздел 4):
  * проверяется ВЕСЬ список, а не до первой ошибки;
  * ответ перечисляет все неизвестные имена сразу;
  * synthetic разрешается только в поле с тем же смыслом;
  * неизвестное имя остаётся ошибкой — догадка запрещена.
"""

from __future__ import annotations

from typing import Any

#: Владельческое имя -> ключ строки канонической витрины.
#: Порядок словаря = порядок колонок по умолчанию в файле.
EXPORT_COLUMNS: dict[str, str] = {
    "task_id": "task_id",
    "pyrus_url": "pyrus_url",
    "form_id": "form_id",
    "source_id": "source_id",
    "source_name": "source_name",
    "payment_date": "payment_date",
    "payment_order_number": "payment_order_number",
    "amount": "amount",
    "currency": "currency",
    "payment_purpose": "payment_purpose",
    "site_object": "site_object",
    "initiator": "initiator",
    "counterparty": "counterparty",
    "INN": "counterparty_inn",
    "KPP": "counterparty_kpp",
    "payer_legal_entity_raw": "payer_legal_entity_raw",
    "payer_legal_entity_display_name": "payer_legal_entity_display_name",
    "payer_legal_entity_normalized_key": "payer_legal_entity_normalized_key",
    "payer_legal_entity_id": "payer_legal_entity_id",
    "payer_candidate_entity_ids": "payer_candidate_entity_ids",
    "payer_match_method": "payer_match_method",
    "payer_confidence": "payer_confidence",
    "payer_reason": "payer_reason",
    "current_step_number": "current_step_number",
    "current_step_name": "current_step_name",
    "current_step_name_source": "current_step_name_source",
    "current_approver": "current_approver",
    "current_responsible": "current_responsible",
    "current_responsible_reason": "current_responsible_reason",
    "approver_reason": "approver_reason",
    "approver_source": "approver_source",
    "approver_confidence": "approver_confidence",
    "payment_status": "payment_status",
    "validation_status": "validation_status",
}

#: Дополнительные колонки, не входящие в набор по умолчанию, но
#: разрешённые явным запросом: провенанс, суммы-компоненты, НДС.
OPTIONAL_COLUMNS: dict[str, str] = {
    "payment_fact_id": "payment_fact_id",
    "planned_payment_date": "planned_payment_date",
    "due_date": "due_date",
    "payment_order_date": "payment_order_date",
    "task_created": "task_created",
    "vat_amount": "vat_amount",
    "vat_rate": "vat_rate",
    "paid_amount": "paid_amount",
    "outstanding_amount": "outstanding_amount",
    "advance_amount": "advance_amount",
    "refund_amount": "refund_amount",
    "expense_category": "expense_category",
    "cost_center": "cost_center",
    "contract_number": "contract_number",
    "counterparty_id": "counterparty_id",
    "counterparty_match_method": "counterparty_match_method",
    "counterparty_reason": "counterparty_reason",
    "counterparty_kpp_reason": "counterparty_kpp_reason",
    "payer_provenance": "payer_provenance",
    "amount_resolution_status": "amount_resolution_status",
    "amount_resolution_rule": "amount_resolution_rule",
    "reason_code": "reason_code",
    "reconciliation_status": "reconciliation_status",
    "confidence": "confidence",
    "mapping_version": "mapping_version",
    "money_field_count": "money_field_count",
    "document_count": "document_count",
    "is_archived": "is_archived",
}

ALL_COLUMNS: dict[str, str] = {**EXPORT_COLUMNS, **OPTIONAL_COLUMNS}

#: syntheticы. Только синонимы того же понятия — ничего не «угадывается».
#: Обе стороны пар source_name/source, INN/inn, KPP/kpp приняты намеренно:
#: живой отказ выгрузки случился ровно из-за того, что владелец назвал
#: колонку так, как она подписана в файле, а не так, как названа внутри.
COLUMN_ALIASES: dict[str, str] = {
    "source": "source_name",
    "inn": "INN",
    "kpp": "KPP",
    "counterparty_inn": "INN",
    "counterparty_kpp": "KPP",
    "amount_total": "amount",
    "pyrus_task_id": "task_id",
    "url": "pyrus_url",
    "current_step": "current_step_number",
    "responsible": "current_responsible",
    "payer_legal_entity": "payer_legal_entity_display_name",
    "payer_legal_entity_canonical": "payer_legal_entity_normalized_key",
    "counterparty_name": "counterparty",
    "payment_due_date": "due_date",
}

#: Денежные колонки — сериализуются строками с копейками (раздел 8).
MONEY_COLUMNS = frozenset({
    "amount", "vat_amount", "paid_amount", "outstanding_amount",
    "advance_amount", "refund_amount",
})

#: Колонки-даты: в XLSX должны стать настоящими датами, не текстом.
DATE_COLUMNS = frozenset({
    "payment_date", "planned_payment_date", "due_date",
    "payment_order_date", "task_created",
})


def default_columns() -> list[str]:
    return list(EXPORT_COLUMNS)


def resolve_column(name: str) -> str | None:
    """Каноническое владельческое имя колонки или None."""
    if name in ALL_COLUMNS:
        return name
    alias = COLUMN_ALIASES.get(name)
    if alias:
        return alias
    lowered = name.strip().lower()
    for known in ALL_COLUMNS:
        if known.lower() == lowered:
            return known
    alias = COLUMN_ALIASES.get(lowered)
    if alias:
        return alias
    return None


def validate(names: list[str]) -> tuple[list[str], list[str], dict[str, str]]:
    """(разрешённые, неизвестные, применённые syntheticы).

    Возвращает ВСЕ неизвестные имена, а не первое: владелец, перечисливший
    тридцать колонок, должен узнать обо всех опечатках за один заход.
    """
    resolved: list[str] = []
    invalid: list[str] = []
    applied: dict[str, str] = {}
    for name in names:
        canonical = resolve_column(name)
        if canonical is None:
            invalid.append(name)
            continue
        if canonical != name:
            applied[name] = canonical
        if canonical not in resolved:
            resolved.append(canonical)
    return resolved, invalid, applied


def available_columns() -> list[str]:
    return sorted(ALL_COLUMNS)


def project(row: dict[str, Any], columns: list[str]) -> dict[str, Any]:
    """Строка витрины -> строка выгрузки в запрошенном наборе колонок."""
    return {name: row.get(ALL_COLUMNS[name]) for name in columns}

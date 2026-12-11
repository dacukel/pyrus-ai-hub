"""GATE E.4C, раздел 7: почему поле пустое — отвечает инструмент, не модель.

Пустое поле без объяснения заставляет собеседника достраивать причину
самостоятельно. Так в ChatGPT появились коды, которых в Hub никогда не
было: VALUE_NOT_RETURNED_BY_GET_PAYMENT_REGISTER, NO_REASON_RETURNED. Это
не галлюцинация на пустом месте — инструмент действительно молчал.

Правило: общий VALUE_NOT_AVAILABLE запрещён, если причину МОЖНО
определить. Коды ниже выводятся из уже сохранённых признаков (архивность
задачи, наличие сырого payload, наличие записи фактов), а не угадываются.
"""

from __future__ import annotations

from typing import Any

# --- current_responsible ---------------------------------------------------

RESPONSIBLE_TASK_TERMINAL = "TASK_TERMINAL"
RESPONSIBLE_NONE_IN_PYRUS = "NO_RESPONSIBLE_IN_PYRUS"
RESPONSIBLE_NO_RAW_PAYLOAD = "NO_RAW_PAYLOAD"
RESPONSIBLE_ROLE_UNASSIGNED = "ROLE_UNASSIGNED"
RESPONSIBLE_API_DATA_MISSING = "API_DATA_MISSING"

# --- контрагент и КПП ------------------------------------------------------

COUNTERPARTY_NOT_IN_FORM = "NO_COUNTERPARTY_FIELD_IN_SOURCE_FORM"
COUNTERPARTY_UNRESOLVED = "COUNTERPARTY_NOT_RESOLVED"
KPP_NOT_IN_SOURCE = "NO_KPP_IN_SOURCE_DATA"
KPP_NOT_APPLICABLE = "KPP_NOT_APPLICABLE_FOR_ENTITY_TYPE"
INN_NOT_IN_SOURCE = "NO_INN_IN_SOURCE_DATA"


def responsible_reason(
    *,
    responsible: str | None,
    is_archived: bool | None,
    has_raw_payload: bool,
    has_task_facts: bool,
) -> str | None:
    """Код причины отсутствия ответственного. None — значение есть.

    Порядок проверок отражает силу признака: завершённая задача не имеет
    ответственного ПО ОПРЕДЕЛЕНИЮ, и это не пробел данных. Дальше
    различаем «нечего было разбирать» (payload не сохранён) и «разобрали,
    ответственного там нет».

    ROLE_UNASSIGNED сюда не попадает намеренно: чтобы отличить «роль на
    шаге не назначена» от «ответственного нет вовсе», нужно расшифровать
    payload каждой задачи, чего путь чтения реестра не делает. Выдавать
    этот код по косвенным признакам значило бы угадывать — а раздел 7
    запрещает ровно это.
    """
    if responsible:
        return None
    if not has_task_facts:
        return RESPONSIBLE_API_DATA_MISSING
    if is_archived:
        return RESPONSIBLE_TASK_TERMINAL
    if not has_raw_payload:
        return RESPONSIBLE_NO_RAW_PAYLOAD
    return RESPONSIBLE_NONE_IN_PYRUS


def kpp_reason(*, kpp: str | None, inn: str | None) -> str | None:
    """Код причины отсутствия КПП. None — значение есть.

    У ИП КПП не существует в принципе (12-значный ИНН физлица), поэтому
    пустота там — не пробел, а свойство сущности. Отличать важно: иначе
    «нет КПП» выглядит как недосинхронизация.
    """
    if kpp:
        return None
    if inn and len(str(inn).strip()) == 12:
        return KPP_NOT_APPLICABLE
    return KPP_NOT_IN_SOURCE


def counterparty_reason(
    *, counterparty_id: int | None, counterparty_name: str | None, stored_reason: str | None
) -> str | None:
    """Код причины отсутствия контрагента. None — значение есть."""
    if counterparty_id is not None:
        return None
    if stored_reason:
        return stored_reason
    if counterparty_name:
        return COUNTERPARTY_UNRESOLVED
    return COUNTERPARTY_NOT_IN_FORM


def annotate_payment_row(row: dict[str, Any]) -> dict[str, Any]:
    """Дописывает *_reason к одной строке платежа.

    Работает по уже выбранным колонкам, без дополнительных запросов:
    признаки (is_archived, has_raw_payload) приходят из той же выборки.
    """
    row["current_responsible_reason"] = responsible_reason(
        responsible=row.get("current_responsible"),
        is_archived=bool(row.get("is_archived")),
        has_raw_payload=bool(row.get("has_raw_payload")),
        has_task_facts=row.get("has_task_facts", True),
    )
    row["counterparty_kpp_reason"] = kpp_reason(
        kpp=row.get("counterparty_kpp"), inn=row.get("counterparty_inn")
    )
    row["counterparty_reason"] = counterparty_reason(
        counterparty_id=row.get("counterparty_id"),
        counterparty_name=row.get("counterparty"),
        stored_reason=row.get("counterparty_reason"),
    )
    return row

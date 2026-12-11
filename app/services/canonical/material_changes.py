"""release candidate 2, раздел 3: массовый доказательный отчёт «что менялось после согласования».

ПОЧЕМУ ПОШТУЧНОГО АУДИТА НЕ ХВАТИЛО. Пары old→new по одной задаче release candidate уже
показал. Но вопрос владельца в сценарии 27 — не про задачу, а про цикл:
«где менялись сумма, получатель, плательщик или назначение после
первоначального согласования». Перебирать для этого задачи по одной руками
модели значит превращать проверку в ручную работу и терять полноту:
пропущенную задачу никто не заметит.

ГРАНИЦА СОГЛАСОВАНИЯ. Изменение до первого одобрения и изменение после
него — разные события с разной ценой. Первое обычно заполнение карточки,
второе меняет то, что уже утвердили. Поэтому у каждой строки указано, была
ли она после границы, и когда эта граница прошла.

ЧЕГО ЗДЕСЬ НЕТ. Подстановки прежнего значения там, где источник его не
отдаёт. Отличать «поле впервые заполнили» от «прежнее значение неизвестно»
обязательно: в первом случае прежнего значения не было, во втором оно было
и потеряно. Смешать их — значит утверждать несуществующий факт.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "owner_rc2_material_changes_v1"

# --- роли полей (раздел 3) -------------------------------------------------

ROLE_AMOUNT = "amount"
ROLE_COUNTERPARTY = "counterparty"
ROLE_COUNTERPARTY_INN = "counterparty_inn"
ROLE_PAYER = "payer_legal_entity"
ROLE_PURPOSE = "payment_purpose"
ROLE_BUDGET_ITEM = "budget_item"
ROLE_SITE_OBJECT = "site_object"
ROLE_DUE_DATE = "payment_due_date"
ROLE_PAYMENT_DATE = "payment_date"
ROLE_ORDER_NUMBER = "payment_order_number"

MATERIAL_ROLES = (
    ROLE_AMOUNT, ROLE_COUNTERPARTY, ROLE_COUNTERPARTY_INN, ROLE_PAYER,
    ROLE_PURPOSE, ROLE_BUDGET_ITEM, ROLE_SITE_OBJECT, ROLE_DUE_DATE,
    ROLE_PAYMENT_DATE, ROLE_ORDER_NUMBER,
)

#: Имя поля Pyrus -> роль. Сопоставление по подстроке, потому что формы
#: называют одно и то же по-разному: «Сумма», «Сумма платежа», «Сумма к
#: оплате». Порядок важен: узкие образцы идут раньше общих, иначе «Сумма
#: НДС» попадёт в сумму платежа и отчёт покажет изменение, которого не было.
_ROLE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("ндс", ""),                      # исключение: НДС не сумма платежа
    ("инн", ROLE_COUNTERPARTY_INN),
    ("наименование (контрагент", ROLE_COUNTERPARTY),
    ("контрагент", ROLE_COUNTERPARTY),
    ("получател", ROLE_COUNTERPARTY),
    ("плательщик", ROLE_PAYER),
    ("юр. лицо", ROLE_PAYER),
    ("назначение", ROLE_PURPOSE),
    ("статья расход", ROLE_BUDGET_ITEM),
    ("объект", ROLE_SITE_OBJECT),
    ("срок оплаты", ROLE_DUE_DATE),
    ("дата платеж", ROLE_PAYMENT_DATE),
    ("данные оплаты", ROLE_PAYMENT_DATE),
    ("платежного поручения", ROLE_ORDER_NUMBER),
    ("сумма", ROLE_AMOUNT),
)

# --- статусы прежнего значения (раздел 3) ---------------------------------

FIRST_SET = "FIRST_SET"
CHANGED = "CHANGED"
CLEARED = "CLEARED"
RESTORED = "RESTORED"
UNKNOWN_PRIOR_VALUE = "UNKNOWN_PRIOR_VALUE"

OLD_VALUE_NOT_AVAILABLE = "OLD_VALUE_NOT_AVAILABLE_FROM_SOURCE"

OLD_VALUE_STATUSES = (FIRST_SET, CHANGED, CLEARED, RESTORED,
                      UNKNOWN_PRIOR_VALUE)

_EMPTY_MARKERS = ("", "группа полей без заполненных значений")

#: Поля-вложения, которые попадают под маркеры ролей по названию, но
#: существенным изменением не являются. «Договор подписанный контрагентом»
#: содержит слово «контрагент» и классифицировался как смена получателя —
#: на деле это загрузка файла. Отчёт о material change обязан говорить о
#: значениях полей, а не о движении документов: для документов есть
#: собственные события ATTACHMENT_ADDED.
_ATTACHMENT_FIELD_MARKERS = (
    "договор подписанный", "подтверждающие документ", "скан", "файл",
    "вложение", "фотоотчет", "фотоотчёт", "приложение к",
)


def role_of(field_name: str | None) -> str | None:
    """Роль поля или None, если оно не относится к существенным."""
    low = (field_name or "").lower()
    if not low:
        return None
    if any(marker in low for marker in _ATTACHMENT_FIELD_MARKERS):
        return None
    for marker, role in _ROLE_PATTERNS:
        if marker in low:
            return role or None
    return None


def _is_empty(value: Any) -> bool:
    return value is None or str(value).strip() in _EMPTY_MARKERS


def _old_value_status(*, old_value: Any, new_value: Any,
                      old_available: bool) -> str:
    if not old_available:
        # Прежнего значения нет в источнике. Это не «поле впервые
        # заполнили»: заполнить его могли и раньше, просто событие не
        # сохранило прежнее состояние.
        return UNKNOWN_PRIOR_VALUE
    if _is_empty(old_value) and not _is_empty(new_value):
        return FIRST_SET
    if not _is_empty(old_value) and _is_empty(new_value):
        return CLEARED
    return CHANGED


_CHANGES_SQL = """
SELECT e.pyrus_task_id,
       t.form_id,
       e.field_id,
       e.field_name,
       e.old_value,
       e.new_value,
       e.old_value_available,
       e.event_at,
       e.actor_name,
       e.confidence,
       e.reason_code,
       e.provenance,
       fa.first_approval_at
FROM task_audit_events e
JOIN pyrus_tasks t ON t.id = e.task_id
LEFT JOIN LATERAL (
    SELECT min(a.event_at) AS first_approval_at
    FROM task_audit_events a
    WHERE a.task_id = e.task_id AND a.event_type IN ('APPROVED', 'REJECTED')
) fa ON true
WHERE e.event_type = 'FIELD_CHANGED'
  -- Отбор существенных полей и границы согласования выполняется здесь, а
  -- не после выборки. Прежде LIMIT применялся к СЫРЫМ событиям: из 9 629
  -- изменений брались 200 новейших, все от только что заведённых задач без
  -- согласований, и изменения цикла до фильтра ролей не доходили вовсе.
  -- Отчёт возвращал ноль при одиннадцати реальных строках.
  AND e.field_name IS NOT NULL
  AND lower(e.field_name) NOT LIKE '%ндс%'
  AND NOT EXISTS (
      SELECT 1 FROM unnest(CAST(:attachment_markers AS text[])) AS skip
       WHERE lower(e.field_name) LIKE '%' || skip || '%'
  )
  AND EXISTS (
      -- CAST, а не `:param::text[]`: постфиксное приведение SQLAlchemy
      -- разбирает как часть имени параметра, и связывание молча не
      -- происходит — запрос падает на отсутствующем параметре.
      SELECT 1 FROM unnest(CAST(:role_markers AS text[])) AS marker
       WHERE lower(e.field_name) LIKE '%' || marker || '%'
  )
{filters}
ORDER BY e.event_at DESC, e.id DESC
LIMIT :limit OFFSET :offset
"""


def get_material_changes(
    db: Session,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    form_id: int | None = None,
    source_id: int | None = None,
    task_ids: list[int] | None = None,
    field_roles: list[str] | None = None,
    after_first_approval: bool | None = None,
    after_step: int | None = None,
    actor: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Изменения существенных полей одним запросом, а не перебором задач."""
    from app.services.canonical import date_contract

    window = date_contract.resolve_window(
        date_from=date_from, date_to=date_to,
        default_axis=date_contract.AXIS_EVENT)

    filters: list[str] = []
    params: dict[str, Any] = {
        "limit": max(1, min(limit, 1000)),
        "offset": max(0, offset),
        # Маркеры существенных полей уходят в SQL, чтобы предел выборки
        # считался по строкам отчёта, а не по всем изменениям подряд.
        "role_markers": [marker for marker, role in _ROLE_PATTERNS if role],
        "attachment_markers": list(_ATTACHMENT_FIELD_MARKERS),
    }
    if window.date_from is not None:
        filters.append("AND e.event_at >= :event_from")
        params["event_from"] = window.date_from
    if window.date_to is not None:
        filters.append("AND e.event_at <= :event_to")
        params["event_to"] = window.date_to
    if form_id is not None:
        filters.append("AND t.form_id = :form_id")
        params["form_id"] = int(form_id)
    if source_id is not None:
        filters.append(
            "AND EXISTS (SELECT 1 FROM pyrus_task_sources ts "
            "WHERE ts.task_id = t.id AND ts.source_id = :source_id)")
        params["source_id"] = int(source_id)
    if task_ids:
        filters.append("AND e.pyrus_task_id = ANY(:task_ids)")
        params["task_ids"] = [int(x) for x in task_ids]
    if actor:
        filters.append("AND e.actor_name ILIKE :actor")
        params["actor"] = f"%{actor}%"
    if after_step is not None:
        filters.append("AND coalesce(e.step_after, e.step_before) >= :after_step")
        params["after_step"] = int(after_step)
    if after_first_approval is True:
        # Тоже в SQL: иначе предел выборки съедали строки, которые этот
        # фильтр всё равно отбросит.
        filters.append("AND fa.first_approval_at IS NOT NULL "
                       "AND e.event_at > fa.first_approval_at")
    elif after_first_approval is False:
        filters.append("AND (fa.first_approval_at IS NULL "
                       "OR e.event_at <= fa.first_approval_at)")

    rows = db.execute(
        text(_CHANGES_SQL.format(filters="\n".join(filters))), params
    ).mappings().all()

    wanted_roles = set(field_roles) if field_roles else set(MATERIAL_ROLES)
    items: list[dict[str, Any]] = []
    counts: dict[str, int] = dict.fromkeys(MATERIAL_ROLES, 0)
    after_approval = 0
    unresolved_old = 0

    for row in rows:
        role = role_of(row["field_name"])
        if role is None or role not in wanted_roles:
            continue

        boundary_at = row["first_approval_at"]
        is_after = bool(boundary_at and row["event_at"] > boundary_at)
        if after_first_approval is True and not is_after:
            continue
        if after_first_approval is False and is_after:
            continue

        status = _old_value_status(
            old_value=row["old_value"], new_value=row["new_value"],
            old_available=row["old_value_available"])
        if status == UNKNOWN_PRIOR_VALUE:
            unresolved_old += 1
        if is_after:
            after_approval += 1
        counts[role] = counts.get(role, 0) + 1

        items.append({
            "task_id": int(row["pyrus_task_id"]),
            "form_id": row["form_id"],
            "field_name": row["field_name"],
            "field_role": role,
            "old_value": row["old_value"],
            "new_value": row["new_value"],
            "changed_at": row["event_at"].isoformat(),
            "changed_by": row["actor_name"],
            "approval_boundary": ("AFTER_FIRST_APPROVAL" if is_after
                                  else "BEFORE_FIRST_APPROVAL" if boundary_at
                                  else "NO_APPROVAL_RECORDED"),
            "approval_boundary_at": (boundary_at.isoformat()
                                     if boundary_at else None),
            "evidence_source": row["provenance"],
            "old_value_status": status,
            "old_value_reason": (OLD_VALUE_NOT_AVAILABLE
                                 if status == UNKNOWN_PRIOR_VALUE else None),
            "confidence": row["confidence"],
            "pyrus_url": f"https://pyrus.com/t#id{int(row['pyrus_task_id'])}",
        })

    return {
        "contract_version": CONTRACT_VERSION,
        "items": items,
        "material_change_count": len(items),
        "after_approval_count": after_approval,
        "amount_change_count": counts.get(ROLE_AMOUNT, 0),
        "counterparty_change_count": (counts.get(ROLE_COUNTERPARTY, 0)
                                      + counts.get(ROLE_COUNTERPARTY_INN, 0)),
        "payer_change_count": counts.get(ROLE_PAYER, 0),
        "purpose_change_count": counts.get(ROLE_PURPOSE, 0),
        "unresolved_old_value_count": unresolved_old,
        "counts_by_role": counts,
        "date_window": window.as_dict(),
        "limit": params["limit"],
        "offset": params["offset"],
        "next_offset": (params["offset"] + params["limit"]
                        if len(rows) >= params["limit"] else None),
        "limitations": (
            "Прежнее значение известно только там, где поле меняли повторно "
            "после начала ведения журнала: Pyrus прежнее значение не "
            f"возвращает. В остальных строках old_value_status="
            f"{UNKNOWN_PRIOR_VALUE}, reason={OLD_VALUE_NOT_AVAILABLE}."
        ),
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def build_events_for_range(
    db: Session,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    source_id: int | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Наполняет журнал по задачам периода: массовый отчёт нужен по всем.

    Журнал строится из уже сохранённого сырого ответа Pyrus — обращений к
    Pyrus здесь нет, режим чтения сохраняется.
    """
    from app.services.canonical import audit_trail, date_contract

    window = date_contract.resolve_window(
        date_from=date_from, date_to=date_to,
        default_axis=date_contract.AXIS_MODIFIED)

    filters = ["t.encrypted_raw_payload IS NOT NULL"]
    params: dict[str, Any] = {"limit": limit}
    if window.date_from is not None:
        filters.append("t.last_modified_date >= :lo")
        params["lo"] = window.date_from
    if window.date_to is not None:
        filters.append("t.last_modified_date <= :hi")
        params["hi"] = window.date_to
    if source_id is not None:
        filters.append(
            "EXISTS (SELECT 1 FROM pyrus_task_sources ts "
            "WHERE ts.task_id = t.id AND ts.source_id = :source_id)")
        params["source_id"] = int(source_id)

    task_ids = db.execute(text(
        "SELECT t.pyrus_task_id FROM pyrus_tasks t WHERE "
        + " AND ".join(filters)
        + " ORDER BY t.last_modified_date DESC LIMIT :limit"
    ), params).scalars().all()

    created = 0
    failed = 0
    for pyrus_task_id in task_ids:
        result = audit_trail.build_events_for_task(
            db, int(pyrus_task_id), commit=False)
        if result.get("error"):
            failed += 1
            continue
        created += result["events_created"]
    db.commit()

    return {
        "contract_version": CONTRACT_VERSION,
        "tasks_scanned": len(task_ids),
        "events_created": created,
        "tasks_without_payload": failed,
        "date_window": window.as_dict(),
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }

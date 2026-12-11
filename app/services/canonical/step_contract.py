"""release candidate 2, раздел 5: номер шага маршрута и номер бизнес-этапа — разные вещи.

ЧТО НАБЛЮДАЛ release candidate. Для части задач после оплаты workflow возвращал этап 4,
тогда как бизнес-поле формы содержало 5. Отчёт строился по названию шага и
raw-полю вместе.

ЧТО ПОКАЗАЛА ПРОВЕРКА. На 400 последних задачах источника 69 значения
совпали в ста случаях из ста; расхождение воспроизвести не удалось. Поэтому
здесь не «исправление» — исправлять нечего, — а контракт: два числа
названы раздельно и снабжены статусом сравнения. Когда они разойдутся,
ответ скажет об этом сам, вместо того чтобы молча выбрать одно.

ПОЧЕМУ ЭТО НЕ ИЗБЫТОЧНО. Молчаливый выбор — худший из возможных: он
выглядит как факт и не оставляет следа. Если бы контракт существовал в
момент наблюдения release candidate, вопрос «какому числу верить» вообще не возник бы.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "owner_rc2_step_contract_v1"

CONSISTENT = "CONSISTENT"
DIVERGENT = "DIVERGENT"
BUSINESS_STAGE_UNKNOWN = "BUSINESS_STAGE_UNKNOWN"
WORKFLOW_STEP_UNKNOWN = "WORKFLOW_STEP_UNKNOWN"

STEP_STATUSES = (CONSISTENT, DIVERGENT, BUSINESS_STAGE_UNKNOWN,
                 WORKFLOW_STEP_UNKNOWN)

#: Имена полей, которыми формы обозначают бизнес-этап. Список, а не одно
#: имя: у разных форм оно называется по-разному, и подставлять первое
#: попавшееся числовое поле нельзя.
_STAGE_FIELD_MARKERS = ("этап согласования", "этап", "стадия")


def _extract_stage(payload: dict[str, Any]) -> tuple[int | None, str | None]:
    """Номер и название бизнес-этапа из разобранных полей задачи."""
    found: tuple[int | None, str | None] = (None, None)

    def walk(fields: list[dict[str, Any]] | None) -> None:
        nonlocal found
        for field in fields or []:
            name = (field.get("name") or "").lower()
            if found[0] is None and any(m in name for m in _STAGE_FIELD_MARKERS):
                value = field.get("value")
                try:
                    found = (int(str(value).strip()), field.get("name"))
                except (TypeError, ValueError):
                    found = (None, field.get("name"))
            inner = field.get("value") or {}
            if isinstance(inner, dict) and inner.get("fields"):
                walk(inner["fields"])

    walk(payload.get("fields"))
    return found


def step_state(db: Session, pyrus_task_id: int) -> dict[str, Any]:
    """Оба номера, названия и статус их согласованности."""
    from app.services.crypto import decrypt_payload

    row = db.execute(text(
        """
        SELECT t.current_step, t.encrypted_raw_payload, tf.business_status
        FROM pyrus_tasks t
        LEFT JOIN task_facts tf ON tf.task_id = t.id
        WHERE t.pyrus_task_id = :tid
        """
    ), {"tid": int(pyrus_task_id)}).mappings().first()

    if row is None:
        return {"error": "TASK_NOT_IN_HUB", "pyrus_task_id": int(pyrus_task_id)}

    workflow_step = row["current_step"]
    stage_number: int | None = None
    stage_name: str | None = None
    step_name: str | None = None

    if row["encrypted_raw_payload"] is not None:
        payload = decrypt_payload(row["encrypted_raw_payload"])
        stage_number, stage_name = _extract_stage(payload)
        approvals = payload.get("approvals") or []
        if workflow_step and 0 < workflow_step <= len(approvals):
            block = approvals[workflow_step - 1]
            if isinstance(block, list) and block:
                first = block[0]
                if isinstance(first, dict):
                    person = first.get("person") or {}
                    step_name = " ".join(
                        str(person[k]) for k in ("last_name", "first_name")
                        if person.get(k)
                    ).strip() or None

    if workflow_step is None:
        status = WORKFLOW_STEP_UNKNOWN
        reason = "маршрут не вернул номер текущего шага"
    elif stage_number is None:
        status = BUSINESS_STAGE_UNKNOWN
        reason = ("в форме нет числового поля бизнес-этапа; "
                  "используется номер шага маршрута")
    elif stage_number == workflow_step:
        status = CONSISTENT
        reason = "номер шага маршрута и бизнес-этап совпадают"
    else:
        status = DIVERGENT
        reason = (f"маршрут сообщает шаг {workflow_step}, форма — этап "
                  f"{stage_number}; для отчётности используется бизнес-этап "
                  "и название шага, номер маршрута приводится справочно")

    return {
        "contract_version": CONTRACT_VERSION,
        "pyrus_task_id": int(pyrus_task_id),
        "workflow_step_number": workflow_step,
        "workflow_step_name": step_name,
        "business_stage_number": stage_number,
        "business_stage_name": stage_name,
        "step_consistency_status": status,
        "step_reason": reason,
        "owner_facing_stage": (
            f"{stage_name or 'этап'} {stage_number}" if stage_number is not None
            else f"шаг маршрута {workflow_step}" if workflow_step is not None
            else "этап неизвестен"
        ),
    }


def divergence_scan(db: Session, *, source_id: int = 69, limit: int = 400
                    ) -> dict[str, Any]:
    """Насколько часто номера расходятся. Измерение, а не предположение."""
    from app.services.crypto import decrypt_payload

    rows = db.execute(text(
        """
        SELECT t.pyrus_task_id, t.current_step, t.encrypted_raw_payload
        FROM pyrus_tasks t
        JOIN pyrus_task_sources ts ON ts.task_id = t.id AND ts.source_id = :sid
        WHERE t.encrypted_raw_payload IS NOT NULL
        ORDER BY t.last_modified_date DESC
        LIMIT :limit
        """
    ), {"sid": int(source_id), "limit": int(limit)}).mappings().all()

    consistent = divergent = unknown = 0
    examples: list[dict[str, Any]] = []
    for row in rows:
        stage_number, _ = _extract_stage(decrypt_payload(row["encrypted_raw_payload"]))
        if stage_number is None or row["current_step"] is None:
            unknown += 1
        elif stage_number == row["current_step"]:
            consistent += 1
        else:
            divergent += 1
            if len(examples) < 10:
                examples.append({
                    "pyrus_task_id": int(row["pyrus_task_id"]),
                    "workflow_step_number": row["current_step"],
                    "business_stage_number": stage_number,
                })

    return {
        "contract_version": CONTRACT_VERSION,
        "source_id": source_id,
        "tasks_scanned": len(rows),
        "consistent_count": consistent,
        "divergent_count": divergent,
        "unknown_count": unknown,
        "divergence_examples": examples,
        "status": CONSISTENT if divergent == 0 else DIVERGENT,
    }

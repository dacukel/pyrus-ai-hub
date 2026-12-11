"""Sprint 1, разделы 7–8: что было, что стало, кто и когда.

ЧТО ПОКАЗАЛА ПРОВЕРКА СЫРЫХ ДАННЫХ. Pyrus возвращает в комментарии массив
`field_updates`, и каждый элемент несёт id поля, его имя, тип и НОВОЕ
значение. Прежнего значения в ответе нет ни в каком виде. Hub при этом
сохранял из комментария только approval_choice, action, reassigned_to и
reset_to_step — то есть имя изменённого поля и новое значение выбрасывались
на входе. Отсюда провал сценария 27: событие «поле изменено» существовало,
а содержание изменения — нет.

ОТКУДА БЕРЁТСЯ OLD VALUE. Только из предыдущего доказанного состояния того
же поля: если поле меняли дважды, новое значение первого изменения и есть
прежнее значение второго. Это не догадка, а запись Pyrus. Для самого
первого изменения прежнего состояния в данных нет, и тогда old_value
остаётся null с прямо названной причиной — реконструировать его запрещено.

ПОЧЕМУ ЖУРНАЛ НЕИЗМЕНЯЕМЫЙ. Событие описывает момент. Пересчитать его из
текущего состояния задачи нельзя: текущее состояние — это результат всех
изменений, а не их история.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models.audit_trail import TaskAuditEvent, TaskFieldSnapshot
from app.db.models.task import PyrusTask

CONTRACT_VERSION = "owner_sprint1_audit_trail_v1"

# --- типы событий (раздел 8) ----------------------------------------------

TASK_CREATED = "TASK_CREATED"
FIELD_CHANGED = "FIELD_CHANGED"
STATUS_CHANGED = "STATUS_CHANGED"
STEP_CHANGED = "STEP_CHANGED"
RETURNED_TO_STEP = "RETURNED_TO_STEP"
ASSIGNED = "ASSIGNED"
REASSIGNED = "REASSIGNED"
APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
APPROVED = "APPROVED"
REJECTED = "REJECTED"
DECISION_REVOKED = "DECISION_REVOKED"
REOPENED = "REOPENED"
CLOSED = "CLOSED"
COMMENT_ADDED = "COMMENT_ADDED"
ATTACHMENT_ADDED = "ATTACHMENT_ADDED"
DOCUMENT_REPLACED = "DOCUMENT_REPLACED"

EVENT_TYPES = (
    TASK_CREATED, FIELD_CHANGED, STATUS_CHANGED, STEP_CHANGED,
    RETURNED_TO_STEP, ASSIGNED, REASSIGNED, APPROVAL_REQUESTED, APPROVED,
    REJECTED, DECISION_REVOKED, REOPENED, CLOSED, COMMENT_ADDED,
    ATTACHMENT_ADDED, DOCUMENT_REPLACED,
)

#: Причина отсутствия прежнего значения. Формулировка длинная намеренно:
#: короткое «null» читается как «было пусто», а это другое утверждение.
OLD_VALUE_NOT_EXPOSED = "OLD_VALUE_NOT_EXPOSED_OR_NOT_CAPTURED"

#: Поля, изменение которых владелец считает material change (сценарий 27).
MATERIAL_FIELD_MARKERS = (
    "сумма", "получател", "плательщик", "назначен", "контрагент",
    "статья", "срок оплаты", "дата платеж",
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _uid(prefix: str, *parts: Any) -> str:
    blob = "|".join(str(p) for p in parts)
    return f"{prefix}_{hashlib.sha256(blob.encode('utf-8')).hexdigest()[:24]}"


def _render(value: Any) -> str | None:
    """Значение поля Pyrus в человекочитаемую строку.

    Справочные и множественные поля приходят структурой; показывать
    владельцу choice_id вместо названия — то же самое, что не показать
    ничего.
    """
    if value is None:
        return None
    if isinstance(value, str | int | float):
        text_value = str(value).strip()
        return text_value or None
    if isinstance(value, dict):
        # Групповое поле и таблица приходят вложенным списком fields.
        # Показывать его сырым JSON бессмысленно: владелец должен прочитать
        # «Сумма: 21000, Валюта: RUB», а не {"fields": [{"id": 31, ...
        nested = value.get("fields")
        if isinstance(nested, list) and nested:
            parts = []
            for item in nested:
                if not isinstance(item, dict):
                    continue
                inner = _render(item.get("value"))
                if inner:
                    parts.append(f"{item.get('name') or item.get('id')}: {inner}")
            if parts:
                return "; ".join(parts)[:1000]
            # Группа есть, но все вложенные значения пусты. Это осмысленный
            # факт («поле очищено»), и сырой JSON здесь сообщил бы меньше,
            # чем прямая фраза.
            return "группа полей без заполненных значений"
        for key in ("choice_names", "values", "text", "name"):
            inner_value = value.get(key)
            if isinstance(inner_value, list) and inner_value:
                # Пустые колонки справочника выкидываются: строка вида
                # ", , , , Недвижимость," не значение, а артефакт склейки.
                items = [str(x).strip() for x in inner_value if str(x).strip()]
                if items:
                    return ", ".join(items)
                continue
            if isinstance(inner_value, str) and inner_value.strip():
                return inner_value.strip()
        for key in ("first_name", "last_name", "email"):
            if value.get(key):
                return " ".join(
                    str(value[k]) for k in ("last_name", "first_name", "email")
                    if value.get(k)
                ).strip()
        if "amount" in value:
            return str(value["amount"])
        return json.dumps(value, ensure_ascii=False, sort_keys=True)[:500]
    if isinstance(value, list):
        rendered = [_render(v) for v in value]
        joined = ", ".join(x for x in rendered if x)
        return joined or None
    return str(value)


def _actor(author: dict[str, Any] | None) -> tuple[int | None, str | None]:
    if not isinstance(author, dict):
        return None, None
    name = " ".join(
        str(author[k]) for k in ("last_name", "first_name") if author.get(k)
    ).strip()
    return author.get("id"), (name or author.get("email"))


def is_material(field_name: str | None) -> bool:
    low = (field_name or "").lower()
    return any(marker in low for marker in MATERIAL_FIELD_MARKERS)


def build_events_for_task(
    db: Session, pyrus_task_id: int, *, commit: bool = True
) -> dict[str, Any]:
    """Строит журнал изменений одной задачи из сырого ответа Pyrus.

    Идемпотентно: событие опознаётся по (задача, комментарий, тип, поле),
    повторный прогон не плодит строк.
    """
    from app.services.crypto import decrypt_payload

    task = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == int(pyrus_task_id))
    ).scalar_one_or_none()
    if task is None:
        return {"error": "TASK_NOT_IN_HUB", "pyrus_task_id": int(pyrus_task_id)}
    if task.encrypted_raw_payload is not None:
        payload = decrypt_payload(task.encrypted_raw_payload)
    elif "comments" in (task.normalized_payload or {}):
        # Источники обычной чувствительности хранятся в открытом виде и без
        # редакции: полный payload с комментариями лежит прямо здесь, и
        # требовать зашифрованную копию незачем. Раньше такие задачи
        # отсеивались как RAW_PAYLOAD_NOT_STORED — 14 195 задач (23%)
        # оставались без истории не из-за отсутствия данных, а потому что
        # их искали не в том поле.
        payload = task.normalized_payload
    else:
        return {"error": "RAW_PAYLOAD_NOT_STORED", "pyrus_task_id": int(pyrus_task_id)}

    comments = payload.get("comments") or []

    existing = {
        (e.source_comment_id, e.event_type, e.field_id): e
        for e in db.execute(
            select(TaskAuditEvent).where(TaskAuditEvent.task_id == task.id)
        ).scalars().all()
    }

    # Последнее известное значение каждого поля — источник old_value для
    # следующего изменения. Заполняется по ходу хронологии, а не задним
    # числом: иначе «предыдущее» оказалось бы будущим.
    last_value: dict[str, str | None] = {}
    created = 0
    events: list[dict[str, Any]] = []

    for comment in comments:
        raw_at = comment.get("create_date")
        try:
            event_at = datetime.datetime.fromisoformat(
                str(raw_at).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        comment_id = comment.get("id")
        actor_id, actor_name = _actor(comment.get("author"))

        # Значения цикла связываются аргументами по умолчанию: без этого
        # замыкание читало бы ПОСЛЕДНИЙ комментарий, и все события задачи
        # получили бы одного автора и одно время.
        def _add(
            event_type: str,
            *,
            _cid: Any = comment_id,
            _at: Any = event_at,
            _aid: Any = actor_id,
            _aname: Any = actor_name,
            **kw: Any,
        ) -> None:
            nonlocal created
            key = (_cid, event_type, kw.get("field_id"))
            if key in existing:
                events.append({"event_type": event_type, "reused": True, **kw})
                return
            row = TaskAuditEvent(
                event_id=_uid("ev", task.id, _cid, event_type,
                              kw.get("field_id")),
                task_id=task.id,
                pyrus_task_id=int(pyrus_task_id),
                event_at=_at,
                actor_id=_aid,
                actor_name=_aname,
                event_type=event_type,
                source_comment_id=_cid,
                source_event_type=event_type,
                payload_hash=task.content_hash,
                provenance="Pyrus comments[].field_updates",
                **kw,
            )
            db.add(row)
            created += 1
            events.append({"event_type": event_type, "reused": False, **kw})

        for update in comment.get("field_updates") or []:
            field_id = str(update.get("id"))
            field_name = update.get("name")
            new_value = _render(update.get("value"))
            known_old = last_value.get(field_id)
            has_old = field_id in last_value
            _add(
                FIELD_CHANGED,
                field_id=field_id,
                field_name=field_name,
                old_value=known_old,
                new_value=new_value,
                old_value_available=has_old,
                new_value_available=new_value is not None,
                confidence="high" if has_old else "medium",
                reason_code=None if has_old else OLD_VALUE_NOT_EXPOSED,
            )
            last_value[field_id] = new_value

        choice = (comment.get("approval_choice")
                  or (comment.get("approvals_added") and APPROVAL_REQUESTED))
        if comment.get("approval_choice"):
            mapping = {"approved": APPROVED, "rejected": REJECTED,
                       "acknowledged": APPROVED, "revoked": DECISION_REVOKED}
            _add(mapping.get(str(choice), APPROVED),
                 approval_after=str(comment["approval_choice"]),
                 new_value_available=True)
        elif comment.get("approvals_added"):
            _add(APPROVAL_REQUESTED, new_value_available=True)

        if comment.get("reassigned_to"):
            _, to_name = _actor(comment["reassigned_to"])
            _add(REASSIGNED, new_value=to_name, new_value_available=bool(to_name))

        if comment.get("reset_to_step") is not None:
            _add(RETURNED_TO_STEP,
                 step_after=int(comment["reset_to_step"]),
                 new_value_available=True)

        if comment.get("attachments") or comment.get("attachment_ids"):
            _add(ATTACHMENT_ADDED, new_value_available=True)

        if comment.get("text") and not comment.get("field_updates"):
            _add(COMMENT_ADDED, new_value_available=True)

    if commit:
        db.commit()
    return {
        "contract_version": CONTRACT_VERSION,
        "pyrus_task_id": int(pyrus_task_id),
        "comments_scanned": len(comments),
        "events_created": created,
        "events_total": len(events),
        "field_changes": sum(1 for e in events if e["event_type"] == FIELD_CHANGED),
        "field_changes_with_old_value": sum(
            1 for e in events
            if e["event_type"] == FIELD_CHANGED and e.get("old_value_available")),
    }


def task_audit_trail(db: Session, pyrus_task_id: int) -> dict[str, Any]:
    """Журнал изменений задачи в порядке времени."""
    rows = db.execute(
        select(TaskAuditEvent)
        .where(TaskAuditEvent.pyrus_task_id == int(pyrus_task_id))
        .order_by(TaskAuditEvent.event_at, TaskAuditEvent.id)
    ).scalars().all()

    events = [{
        "event_id": r.event_id,
        "task_id": r.pyrus_task_id,
        "event_at": r.event_at.isoformat(),
        "actor_id": r.actor_id,
        "actor_name": r.actor_name,
        "actor_role": r.actor_role,
        "event_type": r.event_type,
        "field_id": r.field_id,
        "field_name": r.field_name,
        "old_value": r.old_value,
        "new_value": r.new_value,
        "old_value_available": r.old_value_available,
        "new_value_available": r.new_value_available,
        "step_before": r.step_before,
        "step_after": r.step_after,
        "status_before": r.status_before,
        "status_after": r.status_after,
        "approval_before": r.approval_before,
        "approval_after": r.approval_after,
        "source_comment_id": r.source_comment_id,
        "source_event_type": r.source_event_type,
        "payload_hash": r.payload_hash,
        "provenance": r.provenance,
        "confidence": r.confidence,
        "reason_code": r.reason_code,
        "is_material_field": is_material(r.field_name),
    } for r in rows]

    field_changes = [e for e in events if e["event_type"] == FIELD_CHANGED]
    with_old = [e for e in field_changes if e["old_value_available"]]
    return {
        "contract_version": CONTRACT_VERSION,
        "pyrus_task_id": int(pyrus_task_id),
        "events": events,
        "event_count": len(events),
        "field_change_count": len(field_changes),
        "field_change_with_old_value_count": len(with_old),
        "old_value_coverage_percent": (
            round(100.0 * len(with_old) / len(field_changes), 1)
            if field_changes else 0.0),
        "material_changes": [e for e in field_changes if e["is_material_field"]],
        "limitations": (
            "Pyrus не возвращает прежнее значение поля. Оно известно только "
            "там, где поле менялось повторно и предыдущее состояние "
            "зафиксировано событием; в остальных случаях "
            f"old_value_available=false, reason={OLD_VALUE_NOT_EXPOSED}"
        ),
        "as_of": _now().isoformat(),
    }


def capture_snapshot(db: Session, pyrus_task_id: int, *, commit: bool = True
                     ) -> dict[str, Any]:
    """Снимок задачи на сейчас — основа diff для будущих изменений."""
    task = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == int(pyrus_task_id))
    ).scalar_one_or_none()
    if task is None:
        return {"error": "TASK_NOT_IN_HUB", "pyrus_task_id": int(pyrus_task_id)}

    existing = db.execute(
        select(TaskFieldSnapshot).where(
            TaskFieldSnapshot.task_id == task.id,
            TaskFieldSnapshot.raw_hash == task.content_hash,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {"snapshot_id": existing.snapshot_id, "created": False,
                "reason": "состояние задачи не изменилось с прошлого снимка"}

    fields = {}
    for row in db.execute(text(
        """
        SELECT ff.payment_date, ff.payment_order_number, ff.payment_purpose,
               ff.budget_item, ff.amount_numeric, ff.currency
        FROM financial_facts ff WHERE ff.task_id = :pk LIMIT 50
        """
    ), {"pk": task.id}).mappings().all():
        for k, v in row.items():
            if v is not None:
                fields[k] = (v.isoformat()
                             if isinstance(v, datetime.date | datetime.datetime)
                             else str(v))

    attachments = [
        {"document_id": r[0], "file_name": r[1]}
        for r in db.execute(text(
            "SELECT id, filename FROM documents WHERE task_id = :pk ORDER BY id"
        ), {"pk": task.id}).all()
    ]

    snapshot = TaskFieldSnapshot(
        snapshot_id=_uid("snap", task.id, task.content_hash, _now().isoformat()),
        task_id=task.id,
        pyrus_task_id=int(pyrus_task_id),
        captured_at=_now(),
        source_modified_at=task.last_modified_date,
        raw_hash=task.content_hash,
        typed_field_values=fields,
        attachments=attachments,
        route_state={"current_step": task.current_step,
                     "is_archived": task.is_archived},
        payment_facts={"payment_date": fields.get("payment_date"),
                       "payment_order_number": fields.get("payment_order_number")},
    )
    db.add(snapshot)
    if commit:
        db.commit()
    return {"snapshot_id": snapshot.snapshot_id, "created": True,
            "attachments": len(attachments), "fields": len(fields)}


def attachment_diff(db: Session, pyrus_task_id: int) -> dict[str, Any]:
    """Раздел 9: комплект документов «до» и «после» по доказанным снимкам."""
    snaps = db.execute(
        select(TaskFieldSnapshot)
        .where(TaskFieldSnapshot.pyrus_task_id == int(pyrus_task_id))
        .order_by(TaskFieldSnapshot.captured_at)
    ).scalars().all()

    current = [
        {"document_id": r[0], "file_name": r[1]}
        for r in db.execute(text(
            "SELECT d.id, d.filename FROM documents d "
            "JOIN pyrus_tasks t ON t.id = d.task_id "
            "WHERE t.pyrus_task_id = :tid ORDER BY d.id"
        ), {"tid": int(pyrus_task_id)}).all()
    ]

    if not snaps:
        return {
            "contract_version": CONTRACT_VERSION,
            "pyrus_task_id": int(pyrus_task_id),
            "before": None,
            "after": current,
            "added": [],
            "removed": [],
            "unknown_timing": [d["file_name"] for d in current],
            "reason_code": "NO_PRIOR_SNAPSHOT",
            "limitations": (
                "снимков комплекта до этого момента нет: время появления "
                "файла Pyrus не сообщает, и приписывать файл событию по "
                "догадке запрещено. Сравнение станет доказуемым со "
                "следующего изменения задачи"
            ),
        }

    before = snaps[0].attachments or []
    before_names = {d.get("file_name") for d in before}
    after_names = {d["file_name"] for d in current}
    return {
        "contract_version": CONTRACT_VERSION,
        "pyrus_task_id": int(pyrus_task_id),
        "before_captured_at": snaps[0].captured_at.isoformat(),
        "before": before,
        "after": current,
        "added": sorted(after_names - before_names),
        "removed": sorted(before_names - after_names),
        "unknown_timing": [],
        "reason_code": None,
    }


def coverage(db: Session) -> dict[str, Any]:
    """Покрытие журнала: сколько изменений полей знает прежнее значение."""
    row = db.execute(text(
        """
        SELECT count(*) AS events,
               count(*) FILTER (WHERE event_type = 'FIELD_CHANGED') AS field_changes,
               count(*) FILTER (WHERE event_type = 'FIELD_CHANGED'
                                AND old_value_available) AS with_old,
               count(DISTINCT task_id) AS tasks
        FROM task_audit_events
        """
    )).mappings().one()
    snaps = db.execute(text("SELECT count(*) FROM task_field_snapshots")).scalar_one()
    fc = int(row["field_changes"])
    return {
        "contract_version": CONTRACT_VERSION,
        "events_total": int(row["events"]),
        "tasks_covered": int(row["tasks"]),
        "field_change_events": fc,
        "field_changes_with_old_value": int(row["with_old"]),
        "historical_old_value_coverage_percent": (
            round(100.0 * int(row["with_old"]) / fc, 1) if fc else 0.0),
        "snapshots_total": int(snaps),
        "as_of": _now().isoformat(),
    }

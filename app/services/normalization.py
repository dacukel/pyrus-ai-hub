"""Нормализация задач и комментариев Pyrus для хранения и дедупликации.

Контракт полей задачи подтверждён live-тестом Этапа B (см.
docs/SYNC_DESIGN.md): ответ GET /tasks/{id} — {"task": {...}}.
"""

import copy
import hashlib
import json
from typing import Any

# Поля, изменяющиеся сами по себе без функционального изменения задачи —
# исключаются из content_hash, иначе версия создавалась бы при каждом sync.
# Подтверждено live-тестом Этапа B: steps[].elapsed_time растёт непрерывно.
_VOLATILE_STEP_FIELDS = ("elapsed_time",)


def extract_task(task_response: dict[str, Any]) -> dict[str, Any]:
    """GET /tasks/{id} оборачивает задачу в ключ "task" (подтверждено live-тестом)."""
    task = task_response.get("task")
    return task if isinstance(task, dict) else task_response


def _stable_projection(task: dict[str, Any]) -> dict[str, Any]:
    stable = copy.deepcopy(task)
    steps = stable.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, dict):
                for field in _VOLATILE_STEP_FIELDS:
                    step.pop(field, None)
    return stable


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def compute_task_content_hash(task: dict[str, Any]) -> str:
    """Детерминированный hash содержимого задачи без волатильных технических полей."""
    stable = _stable_projection(task)
    return hashlib.sha256(_canonical_json(stable).encode("utf-8")).hexdigest()


_COMMENT_EVENT_PRIORITY: tuple[tuple[str, str], ...] = (
    ("text", "comment"),
    ("approval_choice", "approval"),
    ("reassigned_to", "reassignment"),
    ("subscribers_added", "subscribers_added"),
    ("added_list_ids", "list_added"),
    ("field_updates", "field_update"),
)

# GATE D.2, раздел 7: живым тестом (2026-08-26, задача 7000000001, GET
# /tasks/{id}) подтверждены реальные структурные поля Pyrus, отсутствовавшие
# в исходной классификации — "reset_to_step" (int, задача возвращена на этот
# этап; сопровождается approvals_rerequested) и "action" (строка "finished"/
# "reopened"). Эти поля проверяются ПЕРЕД "text", т.к. живым примером
# подтверждено: комментарий с reset_to_step МОЖЕТ одновременно нести
# непустой text (бот "Робот проверки лимитов" пишет объясняющий текст при
# возврате на этап) — структурный сигнал точнее текстового совпадения.
# Другие поля из мастер-промпта (step_entered/step_left/archived/
# decision_changed/approval_requested) НЕ добавлены — ни одного реального
# примера в живых данных этого аккаунта не найдено, придумывать имена полей
# запрещено разделом "не выдумывай отсутствующие значения".
_STRUCTURAL_EVENT_PRIORITY: tuple[tuple[str, str, Any], ...] = (
    ("action", "decision_revoked", "reopened"),
    ("action", "closed", "finished"),
    ("reset_to_step", "returned_to_step", None),
)


def classify_comment_event_type(comment: dict[str, Any]) -> str:
    """Определяет тип записи comments: обычный комментарий или системное событие.

    Подтверждено live-тестом Этапа B: comments смешивает пользовательские
    комментарии (есть непустой "text") и системные события без text
    (subscribers_added, approval_choice, reassigned_to, added_list_ids,
    field_updates). Не все события взаимоисключающие — берём первое совпадение
    по приоритету, начиная со структурных полей raздела 7, затем "comment".
    """
    for key, event_type, expected_value in _STRUCTURAL_EVENT_PRIORITY:
        value = comment.get(key)
        if value and (expected_value is None or value == expected_value):
            return event_type
    for key, event_type in _COMMENT_EVENT_PRIORITY:
        value = comment.get(key)
        if value:
            return event_type
    return "system_event"


def _person_ref(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "first_name": value.get("first_name"),
        "last_name": value.get("last_name"),
        "email": value.get("email"),
    }


def extract_comment_event_detail(comment: dict[str, Any]) -> dict[str, Any] | None:
    """GATE C, раздел 5: approval_choice/reassigned_to раньше использовались
    ТОЛЬКО для classify_comment_event_type (какой это тип события), само
    значение нигде не сохранялось — approved/rejected/returned было
    неотличимо друг от друга (все — просто "approval"), а "кому
    переназначена задача" терялось совсем. Возвращает None для типов
    событий без предметного значения (comment/subscribers_added/
    list_added/field_updates/system_event) — не выдумываем структуру там,
    где реального сигнала нет."""
    action = comment.get("action")
    if action in ("reopened", "finished"):
        return {"action": action}
    reset_to_step = comment.get("reset_to_step")
    if reset_to_step:
        return {"reset_to_step": reset_to_step}
    approval_choice = comment.get("approval_choice")
    if approval_choice:
        return {"approval_choice": approval_choice}
    reassigned_to = _person_ref(comment.get("reassigned_to"))
    if reassigned_to:
        return {"reassigned_to": reassigned_to}
    return None


def compute_comment_content_hash(pyrus_task_id: int, comment: dict[str, Any]) -> str:
    canonical = _canonical_json(comment)
    return hashlib.sha256(f"{pyrus_task_id}:{canonical}".encode()).hexdigest()


def resolve_comment_id(pyrus_task_id: int, comment: dict[str, Any]) -> int:
    """pyrus_comment_id. Если Pyrus не прислал id (не встречалось на Этапе B live-тесте,
    но не гарантировано документацией) — детерминированный synthetic id из hash события,
    а не случайный UUID (иначе дедупликация невозможна при повторном sync).
    """
    raw_id = comment.get("id")
    if isinstance(raw_id, int):
        return raw_id
    digest = compute_comment_content_hash(pyrus_task_id, comment)
    # 15 hex-цифр гарантированно помещаются в BigInteger (< 2^63-1) и положительны.
    return int(digest[:15], 16)

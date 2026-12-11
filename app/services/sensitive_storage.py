"""Этап G3, раздел 4: безопасный режим локального хранения для источников
confidential/restricted/highly_restricted.

Полный необработанный ответ Pyrus (значения полей формы: суммы, ФИО,
реквизиты, паспортные данные и т.д.) для таких источников попадает ТОЛЬКО в
зашифрованный столбец (app/services/crypto.py). Обычный normalized_payload
(JSONB, читается напрямую SQL-запросами/поиском/экспортом) хранит только
техническую структуру — то, что нужно для отслеживания статуса/сроков/шагов
без раскрытия введённых пользователем значений (раздел 8: pyrus_is_closed,
current_step, due_date и т.п. должны оставаться читаемыми без расшифровки).
"""

from typing import Any, Literal

from app.db.enums import Sensitivity

CommentStorageMode = Literal["full", "redacted", "encrypted"]

_SAFE_STEP_KEYS = {"step", "date"}
_TASK_STRUCTURAL_KEYS = (
    "id",
    "form_id",
    "create_date",
    "last_modified_date",
    "close_date",
    "due",  # раздел G3B-7: дедлайн — техническое поле, не значение формы
    "is_closed",
    "current_step",
)


def comment_storage_mode(sensitivity: Sensitivity) -> CommentStorageMode:
    """Раздел G3B-1.4: политика хранения текста комментария по sensitivity.

    confidential -> "redacted" (текст не сохраняется вообще, ни в открытом,
    ни в зашифрованном виде — только структура/событие/дата/автор).
    restricted/highly_restricted -> "encrypted" (оригинал уходит в
    encrypted_text, text_redacted остаётся NULL).
    internal (и не аудированные) -> "full" (текущее поведение не меняется).
    """
    if sensitivity in (Sensitivity.RESTRICTED, Sensitivity.HIGHLY_RESTRICTED):
        return "encrypted"
    if sensitivity == Sensitivity.CONFIDENTIAL:
        return "redacted"
    return "full"


def requires_safe_storage(sensitivity: Sensitivity) -> bool:
    """confidential/restricted/highly_restricted — раздел 4 мастер-промпта G3."""
    return sensitivity in (
        Sensitivity.CONFIDENTIAL,
        Sensitivity.RESTRICTED,
        Sensitivity.HIGHLY_RESTRICTED,
    )


def _redact_field(field: dict[str, Any]) -> dict[str, Any]:
    """Оставляет id/type/name поля (нужны для UI/маппинга), убирает value."""
    out: dict[str, Any] = {"id": field.get("id"), "type": field.get("type"), "name": field.get("name")}
    info = field.get("info")
    children = info.get("fields") if isinstance(info, dict) else None
    if isinstance(children, list):
        out["info"] = {"fields": [_redact_field(c) for c in children if isinstance(c, dict)]}
    return out


def redact_task_for_plaintext_storage(full_task: dict[str, Any]) -> dict[str, Any]:
    """Редактированная проекция задачи для normalized_payload чувствительного источника."""
    redacted: dict[str, Any] = {k: full_task[k] for k in _TASK_STRUCTURAL_KEYS if k in full_task}

    steps = full_task.get("steps")
    if isinstance(steps, list):
        redacted["steps"] = [
            {k: v for k, v in step.items() if k in _SAFE_STEP_KEYS}
            for step in steps
            if isinstance(step, dict)
        ]

    fields = full_task.get("fields")
    if isinstance(fields, list):
        redacted["fields"] = [_redact_field(f) for f in fields if isinstance(f, dict)]

    redacted["comment_count"] = len(full_task.get("comments") or [])
    redacted["_storage_mode"] = "redacted_safe_storage"
    return redacted

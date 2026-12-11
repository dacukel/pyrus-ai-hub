"""Собирает безопасный для OpenAI payload: allowlist -> normalization -> redaction.

OpenAI никогда не получает `PyrusTask.normalized_payload` напрямую — только
результат этого конвейера.
"""

from collections.abc import Sequence
from typing import Any

from app.db.models.task import PyrusComment, PyrusTask
from app.services.field_allowlist import get_form_allowlist
from app.services.redaction import RedactionService


def _redact_field_value(value: Any, redactor: RedactionService) -> Any:
    if isinstance(value, str):
        return redactor.redact(value)
    if isinstance(value, dict):
        text = value.get("text") or value.get("name")
        if isinstance(text, str):
            return redactor.redact(text)
        return None
    # числа, bool, None, даты — не текстовые данные, redaction не применим
    return value


def build_ai_payload(
    task: PyrusTask, comments: Sequence[PyrusComment]
) -> tuple[dict[str, Any], dict[str, int]]:
    """Возвращает (payload для OpenAI, отчёт о редактировании — только счётчики)."""
    allowlist = get_form_allowlist(task.form_id)
    redactor = RedactionService()

    raw_fields = task.normalized_payload.get("fields", []) if task.normalized_payload else []
    field_by_id: dict[int, dict[str, Any]] = {}
    for raw_field in raw_fields:
        field_id = raw_field.get("id") if isinstance(raw_field, dict) else None
        if field_id is not None:
            field_by_id[int(field_id)] = raw_field

    payload_fields: dict[str, Any] = {}
    for field_cfg in allowlist.get("allowed_form_fields", []):
        raw_field = field_by_id.get(field_cfg["id"])
        if raw_field is None:
            continue
        if field_cfg.get("transform") == "role_only":
            payload_fields[field_cfg["name"]] = field_cfg["name"]
            continue
        payload_fields[field_cfg["name"]] = _redact_field_value(
            raw_field.get("value"), redactor
        )

    payload_comments: list[dict[str, str]] = []
    included_event_types = set(allowlist.get("comment_event_types_included", ["comment"]))
    if allowlist.get("include_comments", True):
        for comment in comments:
            if comment.event_type not in included_event_types:
                continue
            text = redactor.redact(comment.text_redacted)
            if not text:
                continue
            payload_comments.append(
                {"comment_id": str(comment.pyrus_comment_id), "text": text}
            )

    payload: dict[str, Any] = {
        "task_id": task.pyrus_task_id,
        "create_date": task.create_date.isoformat() if task.create_date else None,
        "last_modified_date": (
            task.last_modified_date.isoformat() if task.last_modified_date else None
        ),
        "current_step": task.current_step,
        "fields": payload_fields,
        "comments": payload_comments,
    }

    return payload, redactor.report()

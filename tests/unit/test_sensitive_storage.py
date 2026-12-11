"""Этап G3, раздел 4/19: redaction для confidential/restricted/highly_restricted."""

from app.db.enums import Sensitivity
from app.services.sensitive_storage import (
    redact_task_for_plaintext_storage,
    requires_safe_storage,
)


def test_requires_safe_storage_matches_section_4_scope() -> None:
    assert requires_safe_storage(Sensitivity.CONFIDENTIAL) is True
    assert requires_safe_storage(Sensitivity.RESTRICTED) is True
    assert requires_safe_storage(Sensitivity.HIGHLY_RESTRICTED) is True
    assert requires_safe_storage(Sensitivity.INTERNAL) is False


_SAMPLE_TASK = {
    "id": 12345,
    "form_id": 999,
    "create_date": "2026-01-01T00:00:00Z",
    "last_modified_date": "2026-01-02T00:00:00Z",
    "close_date": None,
    "is_closed": False,
    "current_step": 2,
    "steps": [
        {"step": 1, "date": "2026-01-01T00:00:00Z", "responsible": {"id": 1, "first_name": "Иван"}},
    ],
    "fields": [
        {"id": 1, "type": "text", "name": "ИНН контрагента", "value": "7000000001"},
        {"id": 2, "type": "money", "name": "Сумма", "value": {"amount": 500000, "currency": "RUB"}},
        {
            "id": 3,
            "type": "form_link",
            "name": "Договор",
            "value": {"task_id": 1},
            "info": {"fields": [{"id": 31, "type": "text", "name": "Расчетный счет", "value": "7000000001"}]},
        },
    ],
    "comments": [{"id": 1, "text": "секретный комментарий"}, {"id": 2, "text": "ещё один"}],
}


def test_redact_keeps_structural_task_fields() -> None:
    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    assert redacted["id"] == 12345
    assert redacted["form_id"] == 999
    assert redacted["is_closed"] is False
    assert redacted["current_step"] == 2


def test_redact_strips_field_values_but_keeps_structure() -> None:
    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    fields = redacted["fields"]
    assert len(fields) == 3
    for f in fields:
        assert "value" not in f
        assert f["id"] is not None
        assert f["type"] is not None
        assert f["name"] is not None


def test_redact_strips_nested_form_link_field_values() -> None:
    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    nested = redacted["fields"][2]["info"]["fields"]
    assert nested[0]["name"] == "Расчетный счет"
    assert "value" not in nested[0]


def test_redact_strips_step_responsible_person_details() -> None:
    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    step = redacted["steps"][0]
    assert "responsible" not in step
    assert step["step"] == 1


def test_redact_replaces_comments_with_count_only() -> None:
    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    assert redacted["comment_count"] == 2
    assert "comments" not in redacted


def test_redact_marks_storage_mode() -> None:
    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    assert redacted["_storage_mode"] == "redacted_safe_storage"


def test_redact_does_not_leak_raw_values_anywhere_in_output() -> None:
    import json

    redacted = redact_task_for_plaintext_storage(_SAMPLE_TASK)
    serialized = json.dumps(redacted, ensure_ascii=False)
    for secret in ("7000000001", "7000000001", "500000", "секретный комментарий"):
        assert secret not in serialized

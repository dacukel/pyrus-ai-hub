from app.services.normalization import (
    classify_comment_event_type,
    compute_comment_content_hash,
    compute_task_content_hash,
    extract_comment_event_detail,
    extract_task,
    resolve_comment_id,
)


def test_extract_task_unwraps_task_key() -> None:
    # Подтверждено live-тестом Этапа B: GET /tasks/{id} возвращает {"task": {...}}.
    response = {"task": {"id": 123, "text": "x"}}
    assert extract_task(response) == {"id": 123, "text": "x"}


def test_extract_task_handles_already_flat_response() -> None:
    response = {"id": 123, "text": "x"}
    assert extract_task(response) == response


def test_content_hash_ignores_elapsed_time_in_steps() -> None:
    # Подтверждено live-тестом: steps[].elapsed_time растёт непрерывно без
    # функционального изменения задачи — не должен влиять на content_hash.
    task_a = {"id": 1, "steps": [{"step": 1, "name": "В работе", "elapsed_time": 100}]}
    task_b = {"id": 1, "steps": [{"step": 1, "name": "В работе", "elapsed_time": 999999}]}
    assert compute_task_content_hash(task_a) == compute_task_content_hash(task_b)


def test_content_hash_changes_on_real_field_change() -> None:
    task_a = {"id": 1, "current_step": 1}
    task_b = {"id": 1, "current_step": 2}
    assert compute_task_content_hash(task_a) != compute_task_content_hash(task_b)


def test_content_hash_is_deterministic_regardless_of_key_order() -> None:
    task_a = {"id": 1, "current_step": 1, "text": "abc"}
    task_b = {"text": "abc", "current_step": 1, "id": 1}
    assert compute_task_content_hash(task_a) == compute_task_content_hash(task_b)


def test_content_hash_does_not_mutate_input() -> None:
    task = {"id": 1, "steps": [{"step": 1, "elapsed_time": 5}]}
    compute_task_content_hash(task)
    assert task["steps"][0]["elapsed_time"] == 5


def test_classify_comment_event_type_regular_comment() -> None:
    comment = {"id": 1, "text": "Проблема решена", "author": {}}
    assert classify_comment_event_type(comment) == "comment"


def test_classify_comment_event_type_approval() -> None:
    comment = {"id": 2, "approval_choice": "approved"}
    assert classify_comment_event_type(comment) == "approval"


def test_classify_comment_event_type_reassignment() -> None:
    comment = {"id": 3, "reassigned_to": {"id": 42}}
    assert classify_comment_event_type(comment) == "reassignment"


def test_classify_comment_event_type_subscribers_added() -> None:
    comment = {"id": 4, "subscribers_added": [{"id": 1}]}
    assert classify_comment_event_type(comment) == "subscribers_added"


def test_classify_comment_event_type_field_update() -> None:
    comment = {"id": 5, "field_updates": [{"field_id": 1}]}
    assert classify_comment_event_type(comment) == "field_update"


def test_classify_comment_event_type_unknown_falls_back_to_system_event() -> None:
    comment = {"id": 6, "some_unknown_key": True}
    assert classify_comment_event_type(comment) == "system_event"


def test_classify_comment_event_type_text_takes_priority() -> None:
    # Комментарий Этапа B: и text, и reassigned_to непустые — приоритет у text.
    comment = {"id": 7, "text": "ok", "reassigned_to": {"id": 1}}
    assert classify_comment_event_type(comment) == "comment"


def test_resolve_comment_id_uses_real_pyrus_id() -> None:
    comment = {"id": 7000000001}
    assert resolve_comment_id(999, comment) == 7000000001


def test_resolve_comment_id_synthesizes_deterministic_id_when_missing() -> None:
    comment = {"create_date": "2026-01-01T00:00:00Z", "subscribers_added": [{"id": 1}]}
    first = resolve_comment_id(999, comment)
    second = resolve_comment_id(999, comment)
    assert first == second
    assert isinstance(first, int)
    assert first > 0


def test_resolve_comment_id_synthetic_differs_for_different_tasks() -> None:
    comment = {"create_date": "2026-01-01T00:00:00Z"}
    assert resolve_comment_id(1, comment) != resolve_comment_id(2, comment)


def test_comment_content_hash_deterministic() -> None:
    comment = {"id": 1, "text": "abc"}
    assert compute_comment_content_hash(42, comment) == compute_comment_content_hash(
        42, comment
    )


def test_extract_comment_event_detail_approval_choice() -> None:
    """GATE C, раздел 5: approval_choice раньше терялся при сохранении —
    все approval-события были неотличимы (approved vs rejected)."""
    comment = {"id": 1, "approval_choice": "rejected"}
    assert extract_comment_event_detail(comment) == {"approval_choice": "rejected"}


def test_extract_comment_event_detail_reassigned_to() -> None:
    """GATE C, раздел 5: reassigned_to раньше терялся — "кому переназначена
    задача" использовалось только для классификации event_type."""
    comment = {"id": 1, "reassigned_to": {"id": 1730, "first_name": "", "last_name": "Pyrus.com", "email": ""}}
    assert extract_comment_event_detail(comment) == {
        "reassigned_to": {"id": 1730, "first_name": "", "last_name": "Pyrus.com", "email": ""}
    }


def test_extract_comment_event_detail_none_for_plain_comment() -> None:
    comment = {"id": 1, "text": "просто комментарий"}
    assert extract_comment_event_detail(comment) is None


def test_extract_comment_event_detail_none_for_system_event_without_signal() -> None:
    comment = {"id": 1, "subscribers_added": [{"id": 5}]}
    assert extract_comment_event_detail(comment) is None


def test_classify_comment_event_type_returned_to_step_wins_over_text() -> None:
    """GATE D.2, раздел 7: живая задача 7000000001 — бот "Робот проверки
    лимитов" пишет объясняющий текст ("Не найден согласованный бюджет...")
    ПРИ ВОЗВРАТЕ задачи на предыдущий этап (reset_to_step=1). Текстовый
    приоритет раньше маскировал это под обычный "comment"."""
    comment = {
        "id": 1, "text": "Не найден согласованный бюджет...", "changed_step": 2,
        "reset_to_step": 1, "approvals_rerequested": [[{"person": {"id": 1}, "step": 2}]],
    }
    assert classify_comment_event_type(comment) == "returned_to_step"


def test_classify_comment_event_type_closed() -> None:
    """GATE D.2, раздел 7: живая задача 7000000001, комментарий 7000000001 —
    action="finished" вместе с approval_choice="approved"; action побеждает
    (задача реально закрылась на этом событии, не просто согласована)."""
    comment = {"id": 1, "approval_choice": "approved", "action": "finished"}
    assert classify_comment_event_type(comment) == "closed"


def test_classify_comment_event_type_decision_revoked_on_reopen() -> None:
    """GATE D.2, раздел 7: живая задача 7000000001, комментарий 7000000001 —
    action="reopened" с approvals_rerequested, без text/approval_choice —
    раньше падало в общий "system_event" без различимого смысла."""
    comment = {
        "id": 1, "action": "reopened",
        "approvals_rerequested": [[{"person": {"id": 1149443}, "step": 5}]],
    }
    assert classify_comment_event_type(comment) == "decision_revoked"


def test_extract_comment_event_detail_reset_to_step() -> None:
    comment = {"id": 1, "text": "...", "reset_to_step": 1}
    assert extract_comment_event_detail(comment) == {"reset_to_step": 1}


def test_extract_comment_event_detail_action_closed() -> None:
    comment = {"id": 1, "approval_choice": "approved", "action": "finished"}
    assert extract_comment_event_detail(comment) == {"action": "finished"}

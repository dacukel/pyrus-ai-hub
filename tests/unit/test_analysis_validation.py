from typing import Any

from app.schemas.analysis import (
    DataQuality,
    Evidence,
    EvidenceSourceType,
    Priority,
    RequestType,
    TaskAnalysisResult,
    TaskStatus,
)
from app.services.analysis.validation import validate_result


def _payload() -> dict[str, Any]:
    return {
        "task_id": 123,
        "fields": {"Проблема": "VPN не работает"},
        "comments": [{"comment_id": "555", "text": "Пробовал переустановить"}],
    }


def _base_result(**overrides: Any) -> TaskAnalysisResult:
    defaults: dict[str, Any] = {
        "task_id": 123,
        "summary": "VPN проблема",
        "request_type": RequestType.INCIDENT,
        "priority": Priority.NORMAL,
        "status": TaskStatus.NEW,
        "data_quality": DataQuality(sufficient=True, missing=[], contradictions=[]),
        "confidence": 0.9,
        "evidence": [],
    }
    defaults.update(overrides)
    return TaskAnalysisResult(**defaults)


def test_valid_result_passes() -> None:
    result = _base_result(
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.FIELD,
                source_id="Проблема",
                reason="Прямое указание проблемы",
                excerpt="VPN не работает",
            )
        ]
    )
    assert validate_result(result, 123, _payload()) is None


def test_wrong_task_id_is_rejected() -> None:
    result = _base_result(task_id=999)
    error = validate_result(result, 123, _payload())
    assert error is not None
    assert "task_id" in error


def test_evidence_referencing_unknown_field_is_rejected() -> None:
    result = _base_result(
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.FIELD,
                source_id="Несуществующее поле",
                reason="x",
                excerpt="x",
            )
        ]
    )
    error = validate_result(result, 123, _payload())
    assert error is not None


def test_evidence_referencing_unknown_comment_id_is_rejected() -> None:
    result = _base_result(
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.COMMENT, source_id="999999", reason="x", excerpt="x"
            )
        ]
    )
    error = validate_result(result, 123, _payload())
    assert error is not None


def test_evidence_excerpt_not_found_in_payload_is_rejected() -> None:
    result = _base_result(
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.FIELD,
                source_id="Проблема",
                reason="x",
                excerpt="выдуманная цитата, которой не было в данных",
            )
        ]
    )
    error = validate_result(result, 123, _payload())
    assert error is not None


def test_valid_comment_evidence_passes() -> None:
    result = _base_result(
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.COMMENT,
                source_id="555",
                reason="Пользователь описал попытку решения",
                excerpt="Пробовал переустановить",
            )
        ]
    )
    assert validate_result(result, 123, _payload()) is None


def test_multiline_excerpt_with_real_newlines_is_found() -> None:
    """Регрессия: json.dumps() экранирует \\n, из-за чего excerpt модели
    (с настоящими переводами строк) не находился в JSON-сериализованном
    payload — обнаружено живым тестом Этапа D на реальной многострочной задаче."""
    payload = {
        "task_id": 1,
        "fields": {"Проблема": "Первая строка\r\nВторая строка\r\nТретья строка"},
        "comments": [],
    }
    result = _base_result(
        task_id=1,
        evidence=[
            Evidence(
                source_type=EvidenceSourceType.FIELD,
                source_id="Проблема",
                reason="x",
                excerpt="Первая строка\nВторая строка",
            )
        ],
    )
    assert validate_result(result, 1, payload) is None

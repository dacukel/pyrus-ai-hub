"""Локальная проверка структурированного результата OpenAI перед сохранением.

Модель никогда не является authoritative источником task_id, и её evidence
должен реально ссылаться на данные, которые мы ей передали (а не на то, что
она "вспомнила" или придумала).
"""

from typing import Any

from app.schemas.analysis import EvidenceSourceType, TaskAnalysisResult


def _collect_strings(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_strings(v, out)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, out)


def _normalize_line_endings(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _build_text_blob(payload: dict[str, Any]) -> str:
    """Конкатенация реальных строковых значений payload (НЕ json.dumps!).

    json.dumps() экранирует переводы строк как двухсимвольную
    последовательность `\\n`, а модель в evidence.excerpt возвращает
    настоящий перевод строки — прямое сравнение с JSON-строкой почти всегда
    ложно проваливается на многострочных полях. Обнаружено живым тестом
    Этапа D — см. docs/DATA_SAFETY.md.
    """
    parts: list[str] = []
    _collect_strings(payload, parts)
    return _normalize_line_endings("\n".join(parts))


def validate_result(
    result: TaskAnalysisResult, expected_pyrus_task_id: int, payload: dict[str, Any]
) -> str | None:
    """Возвращает текст ошибки, если результат невалиден, иначе None."""
    if result.task_id != expected_pyrus_task_id:
        return (
            f"task_id mismatch: ожидался {expected_pyrus_task_id}, "
            f"модель вернула {result.task_id}"
        )

    valid_field_names = set(payload.get("fields", {}).keys())
    valid_comment_ids = {c["comment_id"] for c in payload.get("comments", [])}
    payload_text_blob = _build_text_blob(payload)

    for evidence in result.evidence:
        if (
            evidence.source_type == EvidenceSourceType.FIELD
            and evidence.source_id not in valid_field_names
        ):
            return f"evidence ссылается на несуществующее поле '{evidence.source_id}'"
        if (
            evidence.source_type == EvidenceSourceType.COMMENT
            and evidence.source_id not in valid_comment_ids
        ):
            return f"evidence ссылается на несуществующий comment_id '{evidence.source_id}'"
        if evidence.excerpt and _normalize_line_endings(evidence.excerpt) not in payload_text_blob:
            return f"evidence excerpt не найден во входных данных: {evidence.excerpt[:80]!r}"

    return None

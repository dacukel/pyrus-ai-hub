"""Explicit machine-readable reasons for incomplete Hub responses.

An empty result can mean that a task is outside the synchronized scope, that
the canonical layer is still catching up, or that a document policy blocks
the requested object. These cases are intentionally kept distinct.
"""

from __future__ import annotations

from typing import Any

TASK_NOT_IN_HUB = "TASK_NOT_IN_HUB"
CANONICAL_FACT_NOT_BUILT_YET = "CANONICAL_FACT_NOT_BUILT_YET"
SOURCE_NOT_IN_HUB = "SOURCE_NOT_IN_HUB"
SOURCE_ACCESS_LOST = "SOURCE_ACCESS_LOST"
DOCUMENT_POLICY_BLOCKED = "DOCUMENT_POLICY_BLOCKED"
SECRET_REDACTED = "SECRET_REDACTED"

#: Исходы, которые разрешатся сами по мере работы конвейера — владельцу
#: важно знать, что делать ничего не нужно.
TRANSIENT = frozenset({CANONICAL_FACT_NOT_BUILT_YET})


def not_found(
    reason: str, *, detail: str, retryable: bool | None = None, **extra: Any
) -> dict[str, Any]:
    """Ответ «данных нет» с названной причиной вместо null."""
    return {
        "result": None,
        "status": reason,
        "reason_code": reason,
        "detail": detail,
        "retryable": reason in TRANSIENT if retryable is None else retryable,
        **extra,
    }


def task_not_in_hub(task_id: int) -> dict[str, Any]:
    return not_found(
        TASK_NOT_IN_HUB,
        detail=(
            f"Задача {task_id} не найдена в Hub. Это не отказ в доступе: "
            "задача либо не входит ни в один синхронизируемый источник, "
            "либо ещё не была получена синхронизацией."
        ),
        task_id=task_id,
    )


def canonical_fact_not_built(task_id: int, **extra: Any) -> dict[str, Any]:
    return not_found(
        CANONICAL_FACT_NOT_BUILT_YET,
        detail=(
            f"Задача {task_id} есть в Hub, но канонические факты по ней ещё "
            "не собраны — сборка идёт плановой задачей раз в час. Сырые поля "
            "и хронология уже доступны через get_task_evidence и "
            "get_task_timeline."
        ),
        task_id=task_id,
        **extra,
    )


def source_not_in_hub(source_id: int) -> dict[str, Any]:
    return not_found(
        SOURCE_NOT_IN_HUB,
        detail=f"Источник {source_id} не найден в Hub.",
        source_id=source_id,
    )

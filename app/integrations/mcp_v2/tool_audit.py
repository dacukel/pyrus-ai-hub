"""GATE E.4C, разделы 1/13: журнал вызовов MCP-инструментов.

ПОЧЕМУ ЭТОГО НЕ БЫЛО ВИДНО РАНЬШЕ. Раздел 1 требует показать audit-запись
последнего export_dataset. Её не существовало: audit_log содержал только
события документного конвейера и синхронизаций, а вызовы инструментов не
записывались вообще. То есть на вопрос «что именно попросил клиент и что
Hub ответил» ответить было нечем — оставалось предполагать, а раздел 1
предполагать запрещает.

ЗАПИСЫВАЕТСЯ ОДНА СТРОКА НА ВЫЗОВ, в одном месте — ASGI-миддлвари, через
которую проходит каждый tools/call. Инструмент может дополнить запись
деталями выборки (query_hash, row_count) через record_tool_metrics; если
не дополнил, строка всё равно появится.

ЧЕГО ЗДЕСЬ НЕТ. Значений аргументов: они могут содержать имена, ИНН и
суммы. Пишется ХЭШ аргументов и список их имён — этого достаточно, чтобы
сопоставить два вызова между собой, и недостаточно, чтобы извлечь данные
из журнала.
"""

from __future__ import annotations

import hashlib
import json
from contextvars import ContextVar
from typing import Any

_metrics: ContextVar[dict[str, Any] | None] = ContextVar("mcp_v2_tool_metrics", default=None)

#: Имена аргументов, значения которых не попадают в журнал даже в хэш —
#: их и не должно быть у read-only инструментов, но список явный.
_NEVER_LOG = frozenset({"api_key", "token", "password", "secret"})


def reset_tool_metrics() -> None:
    _metrics.set({})


def record_tool_metrics(**values: Any) -> None:
    """Дополняет запись аудита деталями выборки.

    Вызывается самим инструментом: только он знает query_hash и сколько
    строк реально вернул.
    """
    current = _metrics.get()
    if current is None:
        current = {}
        _metrics.set(current)
    current.update({k: v for k, v in values.items() if v is not None})


def get_tool_metrics() -> dict[str, Any]:
    return dict(_metrics.get() or {})


def arguments_fingerprint(arguments: dict[str, Any] | None) -> tuple[str, list[str]]:
    """(хэш аргументов, отсортированные имена). Значения не сохраняются."""
    safe = {
        k: v for k, v in sorted((arguments or {}).items())
        if k.lower() not in _NEVER_LOG
    }
    blob = json.dumps(safe, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16], sorted(safe)


def write_denial_audit(*, tool_name: str, capability: str, reason: str) -> None:
    """Отдельная запись об ОТКАЗЕ, из того места, где отказ произошёл.

    ПОЧЕМУ ОТДЕЛЬНОЙ ЗАПИСЬЮ, А НЕ ПОЛЕМ В ОБЩЕЙ. Ответ MCP отдаётся как
    text/event-stream с chunked-кодировкой, а инструмент выполняется за
    границей контекста FastMCP: ContextVar, выставленный миддлварью, до
    инструмента не доходит (проверено живым вызовом — пометка
    allowed=False, поставленная в _check_role, до миддлвари не добралась).
    Прочитать вердикт из тела ответа тоже нельзя, не буферизуя поток, а
    буферизация SSE ломает сам транспорт.

    Поэтому отказ пишет тот, кто его выносит. Общая запись миддлвари при
    этом БОЛЬШЕ НЕ УТВЕРЖДАЕТ allowed=true: молча объявлять разрешённым
    то, чего не видел, хуже, чем не знать.
    """
    import datetime

    from app.db.models.audit import AuditLog
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        db.add(
            AuditLog(
                actor="mcp_v2",
                action="mcp_tool_denied",
                entity_type="mcp_tool",
                entity_id=tool_name[:64],
                details_json={
                    "tool": tool_name,
                    "capability": capability,
                    "reason": reason,
                    "allowed": False,
                },
                created_at=datetime.datetime.now(datetime.UTC),
            )
        )
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def write_tool_call_audit(
    *,
    tool_name: str,
    arguments: dict[str, Any] | None,
    key_id: int | None,
    key_prefix: str | None,
    role: str | None,
    status: str,
    duration_ms: int,
    http_status: int,
    metrics: dict[str, Any] | None = None,
) -> None:
    """Пишет строку журнала собственной сессией.

    Отдельная сессия намеренно: вызов инструмента мог откатиться, но факт
    обращения от этого не перестал существовать. Журнал, исчезающий
    вместе с неудачным запросом, бесполезен именно там, где нужен.
    """
    import datetime

    from app.db.models.audit import AuditLog
    from app.db.session import SessionLocal

    args_hash, arg_names = arguments_fingerprint(arguments)
    details: dict[str, Any] = {
        "tool": tool_name,
        "arguments_hash": args_hash,
        "argument_names": arg_names,
        "key_id": key_id,
        "key_prefix": key_prefix,
        "role": role,
        "status": status,
        "duration_ms": duration_ms,
        "http_status": http_status,
        # Вердикт авторизации миддлварь НЕ видит (см. write_denial_audit):
        # он остаётся за границей контекста FastMCP. Отказ ищется по
        # отдельной записи mcp_tool_denied того же инструмента, а не по
        # полю здесь — поле лгало бы.
        "authorization_verdict": "see_mcp_tool_denied_events",
    }
    details.update(metrics or {})

    db = SessionLocal()
    try:
        db.add(
            AuditLog(
                actor=key_prefix or (f"role:{role}" if role else "mcp_v2"),
                action="mcp_tool_call",
                entity_type="mcp_tool",
                entity_id=tool_name[:64],
                details_json=details,
                created_at=datetime.datetime.now(datetime.UTC),
            )
        )
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()

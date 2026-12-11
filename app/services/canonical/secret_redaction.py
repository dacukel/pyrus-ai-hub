"""GATE E.4D.1C.3A, разделы 7/8: редактирование секретов во всех выдачах владельцу.

ЗДЕСЬ НЕТ СВОЕГО ДВИЖКА, И ЭТО НАМЕРЕННО. Обнаружение учётных данных уже
живёт в app/services/redaction.py и уже применяется к комментариям задач с
записью в аудит. Второй параллельный набор регулярных выражений неизбежно
разошёлся бы с первым: одно место научилось бы ловить новую формулировку,
другое нет, и владелец получил бы секрет через тот инструмент, который
забыли обновить. Поэтому здесь только обход структуры, а решение о том,
что является секретом, принимает единственный движок.

ЧТО ДОБАВЛЯЕТ ЭТОТ МОДУЛЬ. Прежде redact_credentials применялся к одному
тексту — комментарию. Ответы инструментов устроены сложнее: словарь со
списками строк, значения полей, строки выгрузки. Здесь структура обходится
целиком, а найденное заменяется во всех строках, до которых можно дойти.

ГРАНИЦА. Владелец вправе видеть кадровые и персональные данные своей
компании — ФИО, паспорта, СНИЛС, зарплатные обсуждения. Режется только
техническое средство доступа: пароль, токен, ключ, строка подключения.
Задача целиком при этом не блокируется — вырезается фрагмент, окружающий
текст сохраняется дословно, иначе теряется смысл, ради которого владелец и
читает переписку.

САМОГО СЕКРЕТА НЕТ НИГДЕ. Ни в ответе, ни в аудите, ни в метаданных
артефакта, ни в логах, ни в выводе тестов. Фиксируются только факт, тип и
место. Отпечаток значения тоже не хранится: короткий пароль подбирается по
хэшу за секунды.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.services.redaction import redact_credentials

REDACTION_MARKER_PREFIX = "[СКРЫТО: "
CONTRACT_VERSION = "gate_e4d1c3a_secret_redaction_v1"

#: Ключи, которые не являются пользовательским текстом: это наши
#: собственные идентификаторы и ссылки. Проверять их — только плодить
#: ложные срабатывания.
_SKIP_KEYS = frozenset({
    "task_id", "form_id", "source_id", "field_id", "comment_id",
    "artifact_id", "query_hash", "task_ids_hash", "content_hash",
    "provenance", "pyrus_url", "pyrus_urls", "secure_download_url",
})


@dataclass
class RedactionFinding:
    """Факт находки. Значения секрета здесь нет и не появится."""

    redaction_type: str
    location: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "redaction_type": self.redaction_type,
            "location": self.location,
            "redaction_reason": (
                "техническое средство доступа не возвращается владельцу "
                "открытым текстом; остальной текст сохранён"
            ),
        }


@dataclass
class RedactionResult:
    value: Any
    findings: list[RedactionFinding] = field(default_factory=list)

    @property
    def secret_detected(self) -> bool:
        return bool(self.findings)

    def summary(self) -> dict[str, Any]:
        by_type: dict[str, int] = {}
        for f in self.findings:
            by_type[f.redaction_type] = by_type.get(f.redaction_type, 0) + 1
        return {
            "secret_detected": True,
            "redaction_applied": True,
            "redaction_count": len(self.findings),
            "redaction_types": sorted(by_type),
            "redaction_counts_by_type": by_type,
            "redaction_reason": (
                "владелец видит кадровые и персональные данные; вырезаны "
                "только пароли, токены, ключи и строки подключения"
            ),
            "contract_version": CONTRACT_VERSION,
            "findings": [f.as_dict() for f in self.findings],
        }


def redact_structure(value: Any, *, location: str = "") -> RedactionResult:
    """Обходит строки, списки и словари, применяя единственный движок."""
    if isinstance(value, str):
        if not value:
            return RedactionResult(value=value)
        redacted, categories = redact_credentials(value)
        return RedactionResult(
            value=redacted,
            findings=[RedactionFinding(redaction_type=c, location=location)
                      for c in categories],
        )
    if isinstance(value, list):
        out_list: list[Any] = []
        findings: list[RedactionFinding] = []
        for i, item in enumerate(value):
            r = redact_structure(item, location=f"{location}[{i}]")
            out_list.append(r.value)
            findings.extend(r.findings)
        return RedactionResult(value=out_list, findings=findings)
    if isinstance(value, dict):
        out_dict: dict[Any, Any] = {}
        findings = []
        for k, v in value.items():
            if k in _SKIP_KEYS:
                out_dict[k] = v
                continue
            r = redact_structure(v, location=f"{location}.{k}" if location else str(k))
            out_dict[k] = r.value
            findings.extend(r.findings)
        return RedactionResult(value=out_dict, findings=findings)
    return RedactionResult(value=value)


def redact_tool_response(
    payload: dict[str, Any], *, location: str = "", audit: Any = None
) -> dict[str, Any]:
    """Редактирует ответ инструмента и объявляет факт редактирования.

    Блок secret_redaction добавляется ТОЛЬКО когда что-то найдено:
    постоянное secret_detected=false в каждом ответе — шум, на фоне
    которого настоящую находку никто не заметит.
    """
    result = redact_structure(payload, location=location)
    out = result.value
    if not isinstance(out, dict):
        return payload
    if result.secret_detected:
        out["secret_redaction"] = result.summary()
        if audit is not None:
            out["secret_redaction"]["audit_event_id"] = audit
    return out

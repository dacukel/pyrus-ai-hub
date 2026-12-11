"""GATE E.4C, разделы 5/6: контракт разрешения ПЛАТЕЛЬЩИКА.

ЧТО БЫЛО СЛОМАНО. Реестр возвращал одновременно `payer_legal_entity_id`
с конкретным числом и `payer_match_method=ambiguous` при пустом
`payer_confidence`. Это не «неточность отображения», а противоречие: либо
плательщик определён — тогда он один, либо не определён — тогда ID
показывать нельзя.

ПОЧЕМУ ТАК ПОЛУЧИЛОСЬ. `payer_match_method` никогда не вычислялся. В
витрину отдавался `legal_entities.match_status` — статус САМОЙ СУЩНОСТИ,
а не способ сопоставления этого платежа с ней. Хуже того, сам статус
проставлялся так (counterparty_matching.get_or_create_legal_entity):
юрлица плательщиков создаются без ИНН, поэтому вторая же встреча того же
имени переводила запись в "ambiguous". То есть «ambiguous» означало
«имя встретилось повторно», а вовсе не «несколько кандидатов». Отсюда и
получилось, что ВСЕ 60 юрлиц и все 26 238 платежей с плательщиком были
помечены неоднозначными, хотя каждое имя разрешается ровно в одну запись.

ЧТО ЗДЕСЬ. Способ сопоставления считается явно, по числу кандидатов, и
инварианты разделов 5/6 выполняются по построению:

  A. однозначно  -> id != None, method из _DETERMINISTIC, confidence != None,
                    candidates == []
  B. неоднозначно -> id == None, method == AMBIGUOUS, confidence == None,
                    candidates == [...], reason == AMBIGUOUS_MULTIPLE_CANDIDATES
  C. не найдено   -> id == None, method == UNRESOLVED, reason == точный код

Выбрать один ID из неоднозначного набора нельзя ни при каких условиях.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical.counterparty_resolution import normalize_name

# --- способы сопоставления -------------------------------------------------

METHOD_CATALOG_ITEM_ID = "catalog_item_id"
METHOD_EXACT_ID = "exact_id"
METHOD_EXACT_NORMALIZED_NAME = "exact_normalized_name"
METHOD_VERIFIED_ALIAS = "verified_alias"
METHOD_INN = "INN"
METHOD_AMBIGUOUS = "ambiguous"
METHOD_UNRESOLVED = "unresolved"

#: Методы, при которых ID обязан быть заполнен, а confidence — известен.
DETERMINISTIC_METHODS = frozenset({
    METHOD_CATALOG_ITEM_ID,
    METHOD_EXACT_ID,
    METHOD_EXACT_NORMALIZED_NAME,
    METHOD_VERIFIED_ALIAS,
    METHOD_INN,
})

# --- коды причин -----------------------------------------------------------

REASON_AMBIGUOUS = "AMBIGUOUS_MULTIPLE_CANDIDATES"
REASON_NO_PAYER_FIELD = "NO_PAYER_FIELD_IN_SOURCE_FORM"
REASON_EMPTY_VALUE = "PAYER_FIELD_EMPTY"
REASON_NO_ENTITY = "NO_MATCHING_LEGAL_ENTITY"
REASON_STALE_LINK = "LINKED_ENTITY_MISSING"

#: Уверенность детерминированных методов. Не «оценка похожести» — это
#: точные совпадения, поэтому значения фиксированы и объяснимы, а не
#: подобраны. Разные методы разной силы: ИНН сильнее имени.
_CONFIDENCE: dict[str, Decimal] = {
    METHOD_CATALOG_ITEM_ID: Decimal("1.00"),
    METHOD_INN: Decimal("1.00"),
    METHOD_EXACT_ID: Decimal("0.99"),
    METHOD_VERIFIED_ALIAS: Decimal("0.95"),
    METHOD_EXACT_NORMALIZED_NAME: Decimal("0.90"),
}

# Кавычки, которыми Pyrus и 1С записывают названия. Приводим к одному виду
# для ОТОБРАЖЕНИЯ; на сопоставление это не влияет (там normalize_name).
_QUOTE_CHARS = '"“”„‟‘’«»'


@dataclass(frozen=True)
class PayerResolution:
    """Ответ контракта раздела 6 — все девять полей, всегда."""

    raw: str | None
    display_name: str | None
    normalized_key: str | None
    entity_id: int | None
    candidate_entity_ids: list[int] = field(default_factory=list)
    match_method: str = METHOD_UNRESOLVED
    confidence: Decimal | None = None
    reason: str | None = None
    provenance: dict[str, Any] = field(default_factory=dict)

    def as_columns(self) -> dict[str, Any]:
        """Плоское представление для витрин и выгрузки."""
        return {
            "payer_legal_entity_raw": self.raw,
            "payer_legal_entity_display_name": self.display_name,
            "payer_legal_entity_normalized_key": self.normalized_key,
            "payer_legal_entity_id": self.entity_id,
            "payer_candidate_entity_ids": list(self.candidate_entity_ids),
            "payer_match_method": self.match_method,
            "payer_confidence": self.confidence,
            "payer_reason": self.reason,
            "payer_provenance": dict(self.provenance),
        }


def display_name(raw: str | None) -> str | None:
    """Имя для человека: ОПФ СОХРАНЯЕТСЯ, кавычки приводятся к «ёлочкам».

    Раздел 6 требует не терять организационно-правовую форму. Каноническое
    имя её снимает («ООО "Ольга"» -> «ольга»), и без исходного невозможно
    отличить компанию от физлица — поэтому для показа берётся сырое имя,
    а не canonical_name.
    """
    if raw is None:
        return None
    value = " ".join(raw.split())
    if not value:
        return None
    # Внутренние кавычки любого вида -> «...». Заменяем парами, чтобы не
    # получить «Ольга» с одной ёлочкой при непарной кавычке в источнике.
    parts = re.split(f"[{re.escape(_QUOTE_CHARS)}]", value)
    if len(parts) >= 3:
        head, inner = parts[0].strip(), parts[1].strip()
        tail = "".join(parts[2:]).strip()
        rebuilt = f"{head} «{inner}»".strip()
        return f"{rebuilt} {tail}".strip() if tail else rebuilt
    return value


def normalized_key(raw: str | None) -> str | None:
    """Ключ сопоставления: без ОПФ, без кавычек, в нижнем регистре."""
    if raw is None:
        return None
    key = normalize_name(raw)
    return key or None


def _unresolved(raw: str | None, reason: str) -> PayerResolution:
    return PayerResolution(
        raw=raw,
        display_name=display_name(raw),
        normalized_key=normalized_key(raw),
        entity_id=None,
        candidate_entity_ids=[],
        match_method=METHOD_UNRESOLVED,
        confidence=None,
        reason=reason,
        provenance={"resolved_by": "payer_resolution", "reason": reason},
    )


def load_entity_index(db: Session) -> dict[str, list[dict[str, Any]]]:
    """Индекс «нормализованный ключ -> юрлица». Один запрос на выгрузку.

    Строится целиком: таблица юрлиц мала (десятки строк), а построчные
    запросы на 26 000 платежей превратили бы выгрузку в N+1.
    """
    rows = db.execute(
        text(
            """
            SELECT id, inn, kpp, raw_name, canonical_name, match_status, occurrences
            FROM legal_entities
            """
        )
    ).mappings().all()

    index: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        entity = dict(row)
        key = normalized_key(row["canonical_name"]) or normalized_key(row["raw_name"])
        if not key:
            continue
        index.setdefault(key, []).append(entity)
    return index


def resolve_payer(
    raw: str | None,
    *,
    stored_entity_id: int | None,
    index: dict[str, list[dict[str, Any]]],
    entity_by_id: dict[int, dict[str, Any]] | None = None,
    inn: str | None = None,
) -> PayerResolution:
    """Разрешение плательщика по контракту разделов 5/6.

    `stored_entity_id` — то, что уже записано в payment_facts. Он НЕ
    принимается на веру: если по имени кандидатов несколько, ответ
    становится неоднозначным, даже когда ID проставлен. Иначе инвариант A
    выполнялся бы только на словах.
    """
    if raw is None or not str(raw).strip():
        reason = REASON_NO_PAYER_FIELD if raw is None else REASON_EMPTY_VALUE
        if stored_entity_id is not None and entity_by_id:
            stored = entity_by_id.get(int(stored_entity_id))
            if stored is not None:
                # Имени в платеже нет, но связь есть — это законный
                # детерминированный случай: сопоставление по ID.
                return PayerResolution(
                    raw=None,
                    display_name=display_name(stored.get("raw_name")),
                    normalized_key=normalized_key(stored.get("canonical_name")),
                    entity_id=int(stored_entity_id),
                    candidate_entity_ids=[],
                    match_method=METHOD_EXACT_ID,
                    confidence=_CONFIDENCE[METHOD_EXACT_ID],
                    reason=None,
                    provenance={
                        "resolved_by": "payer_resolution",
                        "matched_on": "payment_facts.payer_legal_entity_id",
                    },
                )
        return _unresolved(raw, reason)

    key = normalized_key(raw)
    if not key:
        return _unresolved(raw, REASON_EMPTY_VALUE)

    candidates = list(index.get(key, []))

    # ИНН — более сильный признак, чем имя: если он есть и однозначно
    # сужает набор, сопоставление идёт по нему.
    if inn:
        by_inn = [c for c in candidates if (c.get("inn") or "") == inn]
        if len(by_inn) == 1:
            entity = by_inn[0]
            return PayerResolution(
                raw=raw,
                display_name=display_name(raw),
                normalized_key=key,
                entity_id=int(entity["id"]),
                candidate_entity_ids=[],
                match_method=METHOD_INN,
                confidence=_CONFIDENCE[METHOD_INN],
                reason=None,
                provenance={
                    "resolved_by": "payer_resolution",
                    "matched_on": "inn",
                    "inn": inn,
                },
            )

    if len(candidates) == 1:
        entity = candidates[0]
        return PayerResolution(
            raw=raw,
            display_name=display_name(raw),
            normalized_key=key,
            entity_id=int(entity["id"]),
            candidate_entity_ids=[],
            match_method=METHOD_EXACT_NORMALIZED_NAME,
            confidence=_CONFIDENCE[METHOD_EXACT_NORMALIZED_NAME],
            reason=None,
            provenance={
                "resolved_by": "payer_resolution",
                "matched_on": "canonical_name",
                "normalized_key": key,
                # Статус самой записи сохраняем как СПРАВКУ, но он больше
                # не выдаётся за способ сопоставления.
                "entity_match_status": entity.get("match_status"),
            },
        )

    if len(candidates) > 1:
        return PayerResolution(
            raw=raw,
            display_name=display_name(raw),
            normalized_key=key,
            entity_id=None,
            candidate_entity_ids=sorted(int(c["id"]) for c in candidates),
            match_method=METHOD_AMBIGUOUS,
            confidence=None,
            reason=REASON_AMBIGUOUS,
            provenance={
                "resolved_by": "payer_resolution",
                "matched_on": "canonical_name",
                "normalized_key": key,
                "candidate_count": len(candidates),
            },
        )

    if stored_entity_id is not None:
        return _unresolved(raw, REASON_STALE_LINK)
    return _unresolved(raw, REASON_NO_ENTITY)


def check_invariants(resolution: PayerResolution) -> list[str]:
    """Нарушения контракта раздела 5. Пустой список — контракт соблюдён.

    Вынесено в проверяемую функцию, чтобы инвариант можно было прогнать по
    ВСЕМ строкам выгрузки, а не декларировать в комментарии.
    """
    problems: list[str] = []
    method = resolution.match_method

    if method in DETERMINISTIC_METHODS:
        if resolution.entity_id is None:
            problems.append(f"{method}: entity_id обязан быть заполнен")
        if resolution.confidence is None:
            problems.append(f"{method}: confidence обязан быть заполнен")
        if resolution.candidate_entity_ids:
            problems.append(f"{method}: candidate_entity_ids обязан быть пуст")
    elif method == METHOD_AMBIGUOUS:
        if resolution.entity_id is not None:
            problems.append("ambiguous: entity_id обязан быть пуст")
        if resolution.confidence is not None:
            problems.append("ambiguous: confidence обязан быть пуст")
        if len(resolution.candidate_entity_ids) < 2:
            problems.append("ambiguous: кандидатов обязано быть больше одного")
        if resolution.reason != REASON_AMBIGUOUS:
            problems.append(f"ambiguous: reason обязан быть {REASON_AMBIGUOUS}")
    elif method == METHOD_UNRESOLVED:
        if resolution.entity_id is not None:
            problems.append("unresolved: entity_id обязан быть пуст")
        if not resolution.reason:
            problems.append("unresolved: reason обязателен")
    else:
        problems.append(f"неизвестный payer_match_method: {method!r}")

    return problems

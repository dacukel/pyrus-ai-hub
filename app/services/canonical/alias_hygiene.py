"""GATE E.4B, раздел 5: гигиена алиасов контрагентов.

ЗАЧЕМ. «Подтверждённый алиас» обязан быть человекочитаемым названием одной
организации. Живая проверка показала, что в counterparty_aliases лежит
совсем другое: 2269 записей из 2778 — это ЦЕЛЫЕ СТРОКИ каталога Pyrus,
где через запятую перечислено до десяти компаний сразу. По такой строке не
находится ни одна из них, и считать её алиасом бессмысленно.

Классификация делает пригодность явной: exhaustive-проверка должна идти
только по CONFIRMED_ALIAS, а не по всему мусору, иначе процент прохождения
измеряет качество каталога, а не качество поиска.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.canonical.counterparty_resolution import name_components, normalize_name

CONFIRMED_ALIAS = "CONFIRMED_ALIAS"
MALFORMED_COMPOSITE = "MALFORMED_COMPOSITE_CATALOG_VALUE"
MULTIPLE_ENTITIES = "MULTIPLE_ENTITIES_IN_ONE_CELL"
NUMERIC_LITERAL = "NUMERIC_LITERAL"
INN_AS_ALIAS = "INN_STORED_AS_ALIAS"
FALSE_LITERAL = "FALSE_COUNTERPARTY_LITERAL"
AMBIGUOUS_ALIAS = "AMBIGUOUS_ALIAS"
UNRESOLVED_ALIAS = "UNRESOLVED_ALIAS"

# Строки, которые VBA-макрос писал вместо контрагента. Это не организации.
FALSE_LITERALS = frozenset({
    "указан в счете", "не указано", "гибдд", "оплата госпошлины",
    "бухгалтерия", "руководитель транспортного отдела", "бухгалтер по платежам",
})

_INN_RE = re.compile(r"^\d{10}$|^\d{12}$")
_DIGITS_ONLY = re.compile(r"^[\d\s.,-]+$")


def classify_alias(value: str | None) -> str:
    """Класс одного алиаса. Только по форме значения, без обращения к БД."""
    if not value or not value.strip():
        return UNRESOLVED_ALIAS
    raw = value.strip()
    lowered = normalize_name(raw)

    if _INN_RE.match(raw.replace(" ", "")):
        return INN_AS_ALIAS
    if _DIGITS_ONLY.match(raw):
        return NUMERIC_LITERAL
    if lowered in FALSE_LITERALS or raw.strip().lower() in FALSE_LITERALS:
        return FALSE_LITERAL

    # Испорченные выгрузки каталога, где разделителем оказалась НЕ запятая:
    # «ООО "АЛЬФА ФУД". ЗВЕЗДА», «ООО "ФУД-СЕРВИС"0», «ООО "НПО"ИНДУСТРИЯ"».
    # Инициалы («ИП Егорова М.В.») точками не считаются: там одиночные буквы.
    if re.search(r"\.\s+[А-ЯЁA-Z]{2,}", raw):
        return MALFORMED_COMPOSITE
    if re.search(r"[\"«»]\s*\d+\s*$", raw) or re.search(r"\w[\"»]\w", raw):
        return MALFORMED_COMPOSITE

    parts = name_components(raw)
    if len(parts) > 1:
        # Несколько названий в одной ячейке. Разделяем два случая: аккуратно
        # перечисленные через запятую и склейку без разделителя — вторая
        # почти всегда испорченная выгрузка каталога.
        return MULTIPLE_ENTITIES if raw.count(",") >= 1 else MALFORMED_COMPOSITE
    if not lowered:
        return UNRESOLVED_ALIAS
    return CONFIRMED_ALIAS


def classify_all_aliases(db: Session) -> dict[str, Any]:
    """Раскладывает все алиасы контрагентов, у которых есть платежи."""
    rows = db.execute(
        text(
            """
            SELECT a.id, a.counterparty_id, a.source_name, a.normalized_name
            FROM counterparty_aliases a
            WHERE EXISTS (
                SELECT 1 FROM payment_facts pf WHERE pf.counterparty_id = a.counterparty_id
            )
            """
        )
    ).mappings().all()

    by_class: dict[str, int] = {}
    confirmed: list[tuple[int, str]] = []
    for row in rows:
        value = row["source_name"] or row["normalized_name"]
        kind = classify_alias(value)
        by_class[kind] = by_class.get(kind, 0) + 1
        if kind == CONFIRMED_ALIAS and value:
            confirmed.append((row["counterparty_id"], value))

    duplicate_inn = db.execute(
        text(
            """
            SELECT count(*) FROM (
                SELECT inn FROM counterparties
                WHERE inn IS NOT NULL GROUP BY inn HAVING count(*) > 1
            ) q
            """
        )
    ).scalar_one()

    return {
        "total_aliases": len(rows),
        "by_class": by_class,
        "confirmed_aliases": confirmed,
        "confirmed_alias_count": len(confirmed),
        "malformed_composite_count": by_class.get(MALFORMED_COMPOSITE, 0),
        "multiple_entities_count": by_class.get(MULTIPLE_ENTITIES, 0),
        "numeric_alias_count": by_class.get(NUMERIC_LITERAL, 0) + by_class.get(INN_AS_ALIAS, 0),
        "false_literal_count": by_class.get(FALSE_LITERAL, 0),
        "unresolved_count": by_class.get(UNRESOLVED_ALIAS, 0),
        "duplicate_inn_entity_count": duplicate_inn,
        "note": (
            "Подтверждённым алиасом считается только человекочитаемое название "
            "ОДНОЙ организации. Строки каталога с несколькими компаниями, ИНН, "
            "числа и служебные литералы алиасами не являются: по ним не находится "
            "ни одна из перечисленных сущностей, и включать их в процент "
            "прохождения значило бы измерять качество каталога вместо качества "
            "поиска."
        ),
    }

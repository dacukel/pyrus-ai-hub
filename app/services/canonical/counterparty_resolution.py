"""GATE E.2, раздел 7: разрешение контрагента по приоритетной лестнице.

ЗАЧЕМ. Живой дефект: поиск платежей по ИНН 7000000001 находил 8 платежей
за 03.07-23.07.2026 на 643 130,00, а поиск по имени «ИП Иванов Алексей»
возвращал 0. Причина — у этого контрагента в counterparty_aliases НЕТ НИ
ОДНОЙ записи (алиасы есть лишь у 519 из 1486 контрагентов), а
canonical_name хранится как нормализованное полное имя, то есть с
отчеством, которого в запросе нет.

ПРИНЦИП. Лестница приоритетов задана разделом 7 и соблюдается строго:

  1. catalog_item_id      — идентификатор строки справочника Pyrus
  2. ИНН + КПП            — юридически точная пара
  3. ИНН                  — уникален для организации/ИП
  4. подтверждённый алиас — реально встречавшееся написание
  5. нормализованное точное юридическое имя
  6. вероятное совпадение — ОТДЕЛЬНО, не как подтверждённая личность

Нечёткое совпадение имени НИКОГДА не даёт confirmed. Оно возвращается в
отдельном списке `probable`, чтобы владелец видел кандидатов, но не принял
их за факт: «похоже» и «это он» — разные утверждения, и деньги нельзя
приписывать по похожести.

ОСОБЫЙ СЛУЧАЙ ФИО. Для ИП каноническое имя — ФИО целиком, а спрашивают
обычно без отчества. «Иванов Алексей» против «Иванов Алексей Сергеевич» — это
не нечёткое совпадение, а УПОРЯДОЧЕННЫЙ ПРЕФИКС токенов: каждый заданный
токен совпадает с соответствующим по порядку. Такое совпадение
детерминировано и потому допускается как подтверждённое, но помечается
отдельным методом (`person_name_prefix`), чтобы его можно было отличить в
аудите. Одного токена мало: имя само по себе подтверждением не является.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

# Методы сопоставления в порядке убывания надёжности.
METHOD_CATALOG_ITEM = "catalog_item_id"
METHOD_INN_KPP = "inn_kpp"
METHOD_INN = "inn"
METHOD_ALIAS = "verified_alias"
METHOD_EXACT_NAME = "normalized_exact_name"
METHOD_PERSON_PREFIX = "person_name_prefix"
METHOD_NAME_COMPONENT = "name_component_match"
METHOD_PERSON_INITIALS = "person_initials_match"
METHOD_PROBABLE = "probable_name_match"

CONFIRMED_METHODS = frozenset(
    {METHOD_CATALOG_ITEM, METHOD_INN_KPP, METHOD_INN, METHOD_ALIAS,
     METHOD_EXACT_NAME, METHOD_PERSON_PREFIX, METHOD_NAME_COMPONENT,
     METHOD_PERSON_INITIALS}
)

_CONFIDENCE = {
    METHOD_CATALOG_ITEM: 1.0,
    METHOD_INN_KPP: 1.0,
    METHOD_INN: 0.99,
    METHOD_ALIAS: 0.95,
    METHOD_EXACT_NAME: 0.93,
    METHOD_PERSON_PREFIX: 0.90,
    METHOD_NAME_COMPONENT: 0.88,
    METHOD_PERSON_INITIALS: 0.87,
    METHOD_PROBABLE: 0.50,
}

# Организационно-правовые формы: не часть имени, мешают сравнению.
_LEGAL_FORMS = (
    "общество с ограниченной ответственностью", "акционерное общество",
    "публичное акционерное общество", "закрытое акционерное общество",
    "индивидуальный предприниматель",
    "ооо", "оао", "зао", "пао", "ао", "ип", "нко", "ано", "фгуп", "гуп", "муп",
)
_INN_RE = re.compile(r"^\d{10}$|^\d{12}$")
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[\"'«»„“”`]+")


# ОПФ, записанные СЛОВАМИ. Раньше снятие шло по одному токену, поэтому
# «ООО» убиралось, а «общество с ограниченной ответственностью» — нет:
# четыре слова по отдельности в списке не значились. Из-за этого запрос
# «ООО «Примерное кадастровое бюро»» не находил запись, чьё
# canonical_name начинается с полной формы. Снимаем ФРАЗУ целиком.
_LEGAL_PHRASES = tuple(
    sorted((f for f in _LEGAL_FORMS if " " in f), key=len, reverse=True)
)
_LEGAL_TOKENS = frozenset(f for f in _LEGAL_FORMS if " " not in f)


def _strip_legal_forms(text_value: str) -> str:
    """Убирает ОПФ и словами, и аббревиатурой, с начала и с конца."""
    s = text_value
    changed = True
    while changed:
        changed = False
        for phrase in _LEGAL_PHRASES:
            if s.startswith(phrase + " "):
                s = s[len(phrase) + 1 :]
                changed = True
            elif s.endswith(" " + phrase):
                s = s[: -(len(phrase) + 1)]
                changed = True
    tokens = [t for t in s.split(" ") if t]
    while tokens and tokens[0] in _LEGAL_TOKENS:
        tokens.pop(0)
    while tokens and tokens[-1] in _LEGAL_TOKENS:
        tokens.pop()
    return " ".join(tokens)


def name_components(value: str | None) -> list[str]:
    """Разбивает составное значение на отдельные имена.

    В каталогах Pyrus одна ячейка нередко содержит несколько названий через
    запятую: «ПАО "test networks", ПАО "test region"», а в
    counterparty_aliases 2269 записей из 2778 — это вообще строки каталога
    целиком. Считать такую строку ОДНИМ именем нельзя: по ней не находится
    ни одна из компаний, которые в ней перечислены.
    """
    if not value:
        return []
    base = _PUNCT_RE.sub(" ", value.replace(chr(160), " ")).lower()
    # Скобки — тоже разделитель компонентов: «Общество … «Примерное
    # бюро кадастровых работ» (ООО «МБКР»)» содержит ДВА имени одной
    # компании — полное и аббревиатуру. Без этого полное имя не совпадало
    # ни с чем, потому что к нему был приклеен хвост «(ооо мбкр)».
    base = base.replace("(", ",").replace(")", ",")
    parts = [p.strip(" .,") for p in base.split(",")]
    out = []
    for part in parts:
        cleaned = _strip_legal_forms(_WS_RE.sub(" ", part).strip(" .,"))
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def normalize_name(value: str | None) -> str:
    """Нормализация для сравнения: без кавычек, без ОПФ, одинарные пробелы."""
    if not value:
        return ""
    s = _PUNCT_RE.sub(" ", (value or "").replace(chr(160), " ")).lower()
    s = _WS_RE.sub(" ", s).strip(" .,")
    return _strip_legal_forms(s)


def looks_like_inn(value: str | None) -> bool:
    return bool(value and _INN_RE.match(value.strip()))



# Те же ОПФ, что _LEGAL_FORMS, но в виде SQL-совместимого шаблона: нужен,
# чтобы снимать ОПФ и со стороны БАЗЫ, а не только со стороны запроса.
_OPF_SQL_PATTERN = (
    r'(^|\s)(общество с ограниченной ответственностью|акционерное общество|'
    r'публичное акционерное общество|закрытое акционерное общество|'
    r'индивидуальный предприниматель|ооо|оао|зао|пао|ао|ип|фгуп|гуп|муп|нко|ано)(\s|$)'
)


def _normalize_keep_legal_form(value: str | None) -> str:
    """Нормализация БЕЗ снятия ОПФ — вторая форма для симметричного поиска."""
    if not value:
        return ""
    s = _PUNCT_RE.sub(" ", (value or "").replace(chr(160), " ")).lower()
    return _WS_RE.sub(" ", s).strip(" .,")



_INITIALS_RE = re.compile(r"^[а-яёa-z]\.?$")


def _person_initials_match(query_norm: str, stored_norm: str) -> bool:
    """«егорова м.в.» против «егорова марина владимировна».

    Инициалы — это ПЕРВЫЕ БУКВЫ имени и отчества, а не похожее написание:
    сопоставление детерминировано и проверяемо, поэтому допускается как
    подтверждённое. Требуется совпадение фамилии и всех заданных инициалов.
    """
    q_tokens = [t for t in query_norm.replace(".", " . ").split() if t and t != "."]
    s_tokens = [t for t in stored_norm.split() if t]
    if len(q_tokens) < 2 or len(s_tokens) < 2:
        return False
    if q_tokens[0] != s_tokens[0]:
        return False
    q_rest = q_tokens[1:]
    s_rest = s_tokens[1:]
    if not q_rest or len(q_rest) > len(s_rest):
        return False
    for q, full in zip(q_rest, s_rest, strict=False):
        letter = q.replace(".", "")
        if len(letter) != 1:
            return False
        if not full.startswith(letter):
            return False
    return True


@dataclass
class CounterpartyMatch:
    counterparty_id: int
    canonical_name: str | None
    inn: str | None
    kpp: str | None
    matched_alias: str | None
    match_method: str
    match_confidence: float
    occurrences: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_SELECT = """
    SELECT c.id, c.canonical_name, c.raw_name, c.inn, c.kpp, c.occurrences
    FROM counterparties c
"""


def _row_to_match(row: Any, method: str, alias: str | None = None) -> CounterpartyMatch:
    return CounterpartyMatch(
        counterparty_id=row.id,
        canonical_name=row.canonical_name,
        inn=row.inn,
        kpp=row.kpp,
        matched_alias=alias,
        match_method=method,
        match_confidence=_CONFIDENCE[method],
        occurrences=row.occurrences,
    )


def resolve_counterparty(
    db: Session,
    *,
    query: str | None = None,
    inn: str | None = None,
    kpp: str | None = None,
    catalog_item_id: int | None = None,
) -> dict[str, Any]:
    """Возвращает подтверждённые совпадения и, отдельно, вероятные.

    `query` может быть и ИНН, и именем — распознаётся по форме строки,
    чтобы владельцу не приходилось выбирать поле.
    """
    if query and looks_like_inn(query) and not inn:
        inn = query.strip()
        query = None

    confirmed: list[CounterpartyMatch] = []
    probable: list[CounterpartyMatch] = []
    steps: list[str] = []

    # 1. catalog_item_id
    if catalog_item_id is not None:
        steps.append(METHOD_CATALOG_ITEM)
        rows = db.execute(
            text(
                _SELECT
                + """
                JOIN pyrus_catalog_links l ON l.counterparty_id = c.id
                WHERE l.catalog_item_id = :item_id
                """
            ),
            {"item_id": catalog_item_id},
        ).all()
        confirmed.extend(_row_to_match(r, METHOD_CATALOG_ITEM) for r in rows)

    # 2-3. ИНН (+КПП)
    if not confirmed and inn:
        if kpp:
            steps.append(METHOD_INN_KPP)
            rows = db.execute(
                text(_SELECT + " WHERE c.inn = :inn AND c.kpp = :kpp"),
                {"inn": inn.strip(), "kpp": kpp.strip()},
            ).all()
            confirmed.extend(_row_to_match(r, METHOD_INN_KPP) for r in rows)
        if not confirmed:
            steps.append(METHOD_INN)
            rows = db.execute(
                text(_SELECT + " WHERE c.inn = :inn"), {"inn": inn.strip()}
            ).all()
            confirmed.extend(_row_to_match(r, METHOD_INN) for r in rows)

    normalized = normalize_name(query)

    # 4. подтверждённый алиас
    if not confirmed and normalized:
        steps.append(METHOD_ALIAS)
        rows = db.execute(
            text(
                _SELECT
                + """
                JOIN counterparty_aliases a ON a.counterparty_id = c.id
                WHERE a.normalized_name = :name
                   OR lower(btrim(a.source_name)) = :name
                """
            ),
            {"name": normalized},
        ).all()
        confirmed.extend(_row_to_match(r, METHOD_ALIAS, alias=query) for r in rows)

    # 5. точное нормализованное юридическое имя
    #
    # СИММЕТРИЯ ОБЯЗАТЕЛЬНА. Первая версия убирала ОПФ только из ЗАПРОСА
    # («АО "ОПТИКОМ"» -> «оптиком»), а сравнивала с canonical_name, где ОПФ
    # сохранена («ао оптиком»). Совпадения не было, и 29 из 526 реальных
    # контрагентов книги не находились по своему же имени из реестра.
    # Поэтому сравниваем обе формы: с ОПФ и без неё, с обеих сторон.
    if not confirmed and normalized:
        steps.append(METHOD_EXACT_NAME)
        with_form = _normalize_keep_legal_form(query)
        rows = db.execute(
            text(
                _SELECT
                + """
                WHERE c.canonical_name = :name
                   OR lower(c.raw_name) = :name
                   OR c.canonical_name = :with_form
                   OR lower(c.raw_name) = :with_form
                   OR regexp_replace(lower(c.canonical_name), :opf, '', 'g') = :name
                """
            ),
            {"name": normalized, "with_form": with_form, "opf": _OPF_SQL_PATTERN},
        ).all()
        confirmed.extend(_row_to_match(r, METHOD_EXACT_NAME) for r in rows)

    # 5b. ФИО без отчества — упорядоченный префикс токенов, не нечёткость.
    if not confirmed and normalized:
        tokens = normalized.split(" ")
        if len(tokens) >= 2:
            steps.append(METHOD_PERSON_PREFIX)
            rows = db.execute(
                text(
                    _SELECT
                    + """
                    WHERE c.canonical_name = :name
                       OR c.canonical_name LIKE :prefix
                    """
                ),
                {"name": normalized, "prefix": normalized + " %"},
            ).all()
            confirmed.extend(_row_to_match(r, METHOD_PERSON_PREFIX) for r in rows)

    # 5c. Составные имена: сравниваем ПОКОМПОНЕНТНО.
    #
    # «ПАО «test networks»» не находилось, потому что в БД
    # canonical_name — «test networks, пао test region», то есть
    # две компании в одной ячейке. Совпадение компонента — детерминированное
    # равенство строк, а не нечёткость, поэтому это подтверждённый метод.
    if not confirmed and normalized:
        steps.append(METHOD_NAME_COMPONENT)
        query_parts = [p for p in name_components(query) if len(p) >= 4]
        seen_ids: set[int] = set()
        for part in query_parts:
            # Кандидатов ищем ПО КОМПОНЕНТУ, а не по всей склейке: строка
            # «МЕТРО КЭШ ЭНД КЕРРИ, БЕСТ ФУД, МАРС» целиком не совпадает ни
            # с одним canonical_name, поэтому поиск по ней не находил
            # ничего — 2483 «провала» были именно этим.
            candidates = db.execute(
                text(
                    _SELECT
                    + """
                    WHERE c.canonical_name ILIKE :like OR lower(c.raw_name) ILIKE :like
                    ORDER BY c.occurrences DESC NULLS LAST
                    LIMIT 50
                    """
                ),
                {"like": f"%{part}%"},
            ).all()
            for row in candidates:
                if row.id in seen_ids:
                    continue
                stored_parts = set(name_components(row.canonical_name)) | set(
                    name_components(row.raw_name)
                )
                # Совпадение КОМПОНЕНТА — точное равенство строк, а не
                # похожесть: «бест фуд» == «бест фуд». Подстрока сюда не
                # годится, иначе «марс» совпал бы с «марсианские поля».
                if part in stored_parts:
                    seen_ids.add(row.id)
                    confirmed.append(_row_to_match(row, METHOD_NAME_COMPONENT, alias=part))

    # 5d. ФИО по инициалам: «ИП Егорова М.В.» -> «егорова марина владимировна».
    if not confirmed and normalized and "." in (query or ""):
        steps.append(METHOD_PERSON_INITIALS)
        surname = normalized.split(" ")[0]
        if len(surname) >= 3:
            for row in db.execute(
                text(_SELECT + " WHERE c.canonical_name LIKE :pref LIMIT 50"),
                {"pref": surname + " %"},
            ).all():
                if _person_initials_match(normalized, row.canonical_name or ""):
                    confirmed.append(_row_to_match(row, METHOD_PERSON_INITIALS))

    # 6. вероятные — ОТДЕЛЬНО, никогда не как подтверждённые
    if normalized:
        steps.append(METHOD_PROBABLE)
        confirmed_ids = {m.counterparty_id for m in confirmed}
        rows = db.execute(
            text(
                _SELECT
                + """
                WHERE (c.canonical_name ILIKE :like OR c.raw_name ILIKE :like)
                ORDER BY c.occurrences DESC NULLS LAST
                LIMIT 20
                """
            ),
            {"like": f"%{normalized}%"},
        ).all()
        probable.extend(
            _row_to_match(r, METHOD_PROBABLE) for r in rows if r.id not in confirmed_ids
        )

    return {
        "query": query,
        "inn": inn,
        "kpp": kpp,
        "normalized_query": normalized or None,
        "confirmed": [m.as_dict() for m in confirmed],
        "probable": [m.as_dict() for m in probable],
        "confirmed_count": len(confirmed),
        "probable_count": len(probable),
        "methods_attempted": steps,
        "resolution_note": (
            "Лестница приоритетов: catalog_item_id -> ИНН+КПП -> ИНН -> алиас -> "
            "точное нормализованное имя -> префикс ФИО. Нечёткое совпадение имени "
            "НИКОГДА не попадает в confirmed: оно возвращается в probable, потому "
            "что «похоже» и «это он» — разные утверждения, и приписывать платежи "
            "по похожести нельзя. Пустой confirmed при непустом probable означает "
            "«кандидаты есть, личность не подтверждена», а не «ничего не найдено»."
        ),
    }


def resolve_single_counterparty_id(
    db: Session, *, query: str | None = None, inn: str | None = None, kpp: str | None = None
) -> int | None:
    """Один идентификатор, если он однозначен. Иначе None.

    Намеренно не «берёт первый»: несколько подтверждённых совпадений — это
    нерешённый конфликт нормализации, и молча выбрать одного контрагента
    значит приписать ему чужие платежи.
    """
    result = resolve_counterparty(db, query=query, inn=inn, kpp=kpp)
    confirmed = result["confirmed"]
    if len(confirmed) == 1:
        return int(confirmed[0]["counterparty_id"])
    return None

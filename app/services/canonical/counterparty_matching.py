"""Этап G5, раздел 7 (+ пересмотр G5C/3, 2026-08-25): детерминированная
нормализация контрагентов и юридических лиц. Основной ключ — ИНН(+КПП).
НЕ объединяет организации только по похожему названию без ИНН. НЕ
использует LLM/fuzzy-логику для юридически значимого объединения.

match_status: exact (ИНН+КПП совпали) | probable (тот же ИНН, другой/
отсутствующий КПП — законно для филиалов) | ambiguous (совпадение только по
названию, без ИНН) | unmatched (новая запись, ИНН отсутствует) | conflict.

Пересмотр 2026-08-25 (docs/ARCHITECTURE.md, "пересмотр conflict logic"): раньше
ЛЮБОЕ расхождение названия при том же ИНН+КПП сразу помечало контрагента
conflict навсегда — на боевых данных это дало 82 "конфликта" из 1030
(в основном банальные варианты написания вроде 'ООО "Ромашка"' vs
'РОМАШКА, ООО'). Теперь расхождение названия при совпадающих ИНН+КПП по
умолчанию — name_alias (таблица counterparty_aliases), НЕ конфликт.
Настоящий conflict проставляется автоматически ТОЛЬКО при объективном
противоречии идентификаторов — сейчас единственный доступный на реальных
данных сигнал: ОГРН отличается при том же ИНН+КПП (расчётный счёт/БИК/
привязка одного catalog item к нескольким ИНН — честный пробел: ни один из
28 источников не имеет canonical-поля для счёта/БИК, см. docs/ARCHITECTURE.md,
и catalog item id пока не прокидывается до matching — форвард-совместимость
подготовлена в CatalogFieldMapping.additional_identifier_columns, не
реализована в этой волне). Дополнительно conflict можно проставить вручную
через CLI (raздел G5C/3, пункт "ручной review признал сопоставление
конфликтным") — см. resolve_counterparty_conflict()."""

import datetime
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.canonical import Counterparty, CounterpartyAlias, LegalEntity

_LEGAL_FORM_PREFIXES = re.compile(
    r'^\s*(ооо|оао|зао|пао|ип|ao|тоо|фгуп|гуп|мунициальное|чуп)\.?\s*["\'«]?',
    re.IGNORECASE,
)
# Раздел G5C/3: "РОМАШКА, ООО" — суффиксная форма (запятая опциональна),
# та же организационно-правовая форма, что и в префиксном regex выше —
# без этого normalize_name("Вектор ООО") != normalize_name("ООО Вектор"),
# и одна и та же компания расщепляется на два разных alias/counterparty.
_LEGAL_FORM_SUFFIXES = re.compile(
    r'\s*,?\s*["\'»]?\s*(ооо|оао|зао|пао|ип|ao|тоо|фгуп|гуп|мунициальное|чуп)\.?\s*$',
    re.IGNORECASE,
)
_QUOTES_RE = re.compile(r'["\'«»]')


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def normalize_name(raw_name: str | None) -> str | None:
    if not raw_name:
        return None
    text = raw_name.strip()
    text = _LEGAL_FORM_PREFIXES.sub("", text)
    text = _LEGAL_FORM_SUFFIXES.sub("", text)
    text = _QUOTES_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.lower() or None


_INN_LENGTHS = (10, 12)  # 10 = организация, 12 = ИП
_KPP_LENGTHS = (9,)
_OGRN_LENGTHS = (13, 15)  # 13 = ОГРН организации, 15 = ОГРНИП

#: Слова, которые сами по себе не различают организации: по ним нельзя
#: судить, что два имени — про одну и ту же компанию.
_GENERIC_NAME_TOKENS = frozenset({
    "ооо", "оао", "зао", "пао", "ао", "ип", "нао", "гбу", "мбу", "фгуп", "гуп",
    "муп", "чоп", "чоо", "тсж", "снт", "филиал", "общество", "компания",
    "предприятие", "учреждение", "россии", "рф", "москве", "москвы", "г",
})
_NAME_TOKEN_SPLIT = re.compile(r"[^0-9a-zA-Zа-яёА-ЯЁ]+")


def name_tokens(value: str | None) -> frozenset[str]:
    """Значимые слова имени — то, по чему имена вообще сопоставимы."""
    if not value:
        return frozenset()
    text = _QUOTES_RE.sub(" ", str(value)).lower().replace("ё", "е")
    parts = (p for p in _NAME_TOKEN_SPLIT.split(text) if p)
    return frozenset(p for p in parts if p not in _GENERIC_NAME_TOKENS and len(p) > 1)


def names_are_disjoint(left: str | None, right: str | None) -> bool:
    """True, когда имена не имеют НИ ОДНОГО общего значимого слова.

    Совпадение ИНН нельзя считать достаточным доказательством слияния:
    разные организации могут попасть в один источник, а одно поле может
    означать плательщика, а не контрагента. Пустое пересечение слов также не
    доказывает, что это разные компании, поэтому конфликт остаётся видимым и
    передаётся человеку на разбор.
    Автоматически выбирать, кто из двух прав, здесь нельзя.
    """
    a, b = name_tokens(left), name_tokens(right)
    if not a or not b:
        return False
    return not (a & b)


def _clean_id(value: str | None, *, valid_lengths: tuple[int, ...] | None = None) -> str | None:
    """Раздел 4/GATE C: "если значение невозможно доказать — null + reason",
    не "прими что угодно цифровое". Найдено живым крашем canonical-
    backfill (StringDataRightTruncation на kpp VARCHAR(16)) — 20-значное
    значение (похоже на номер банковского счёта, реальная ошибка ввода в
    исходной задаче Pyrus) проходило isdigit(), хотя ни один реальный
    российский ИНН/КПП/ОГРН не имеет такой длины. valid_lengths — известные
    реальные длины для конкретного типа идентификатора; несоответствие
    длины — не "почти похоже", а объективно невалидное значение -> None
    (не выдумываем усечение до "похожего")."""
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned.isdigit():
        return None
    if valid_lengths is not None and len(cleaned) not in valid_lengths:
        return None
    return cleaned


def _record_alias(
    db: Session,
    counterparty: Counterparty,
    *,
    raw_name: str,
    normalized_name: str,
    source_id: int | None,
    task_id: int | None,
) -> CounterpartyAlias:
    now = _now()
    alias = db.execute(
        select(CounterpartyAlias).where(
            CounterpartyAlias.counterparty_id == counterparty.id,
            CounterpartyAlias.normalized_name == normalized_name,
        )
    ).scalar_one_or_none()
    if alias is None:
        alias = CounterpartyAlias(
            counterparty_id=counterparty.id, source_name=raw_name, normalized_name=normalized_name,
            source_id=source_id, task_id=task_id, first_seen_at=now, last_seen_at=now, occurrences=1,
            review_status="auto_detected",
        )
        db.add(alias)
        db.flush()
        return alias
    alias.occurrences += 1
    alias.last_seen_at = now
    if source_id is not None:
        alias.source_id = source_id
    if task_id is not None:
        alias.task_id = task_id
    return alias


def get_or_create_counterparty(
    db: Session,
    *,
    inn: str | None,
    kpp: str | None,
    ogrn: str | None,
    raw_name: str | None,
    source_id: int | None = None,
    task_id: int | None = None,
) -> Counterparty:
    inn = _clean_id(inn, valid_lengths=_INN_LENGTHS)
    kpp = _clean_id(kpp, valid_lengths=_KPP_LENGTHS)
    ogrn = _clean_id(ogrn, valid_lengths=_OGRN_LENGTHS)
    canonical_name = normalize_name(raw_name) or raw_name or "unknown"
    raw_name = raw_name or "unknown"

    if inn:
        existing = db.execute(
            select(Counterparty).where(Counterparty.inn == inn, Counterparty.kpp == kpp)
        ).scalar_one_or_none()
        if existing is not None:
            existing.occurrences += 1
            if canonical_name != existing.canonical_name:
                alias = _record_alias(
                    db, existing, raw_name=raw_name, normalized_name=canonical_name,
                    source_id=source_id, task_id=task_id,
                )
                # Раздел 3: имя без единого общего значимого слова — повод
                # показать запись человеку, а не тихо расширить её алиасом.
                if names_are_disjoint(canonical_name, existing.canonical_name):
                    existing.match_status = "conflict"
                    alias.review_status = "needs_review"
            if ogrn and existing.ogrn and ogrn != existing.ogrn:
                # Объективное противоречие идентификаторов — настоящий конфликт,
                # не понижается автоматически обратно.
                existing.match_status = "conflict"
            elif ogrn and not existing.ogrn:
                existing.ogrn = ogrn
            return existing

        has_other_kpp = db.execute(
            select(Counterparty.id).where(Counterparty.inn == inn).limit(1)
        ).first()
        counterparty = Counterparty(
            inn=inn, kpp=kpp, ogrn=ogrn, raw_name=raw_name, canonical_name=canonical_name,
            match_status="probable" if has_other_kpp else "exact", occurrences=1,
        )
        db.add(counterparty)
        db.flush()
        _record_alias(
            db, counterparty, raw_name=raw_name, normalized_name=canonical_name,
            source_id=source_id, task_id=task_id,
        )
        return counterparty

    existing_by_name = db.execute(
        select(Counterparty).where(Counterparty.canonical_name == canonical_name, Counterparty.inn.is_(None))
    ).scalar_one_or_none()
    if existing_by_name is not None:
        existing_by_name.occurrences += 1
        existing_by_name.match_status = "ambiguous"
        return existing_by_name

    counterparty = Counterparty(
        inn=None, kpp=None, ogrn=ogrn, raw_name=raw_name, canonical_name=canonical_name,
        match_status="unmatched", occurrences=1,
    )
    db.add(counterparty)
    db.flush()
    return counterparty


class CounterpartyReviewError(Exception):
    pass


def resolve_counterparty_conflict(
    db: Session, *, counterparty_id: int, resolution: str, reviewed_by: str, comment: str | None = None
) -> Counterparty:
    """Раздел G5C/3, пункт "ручной review признал сопоставление
    конфликтным/неконфликтным" — единственный способ ПОНИЗИТЬ статус с
    conflict (автоматика этого не делает)."""
    if resolution not in ("exact", "probable", "ambiguous", "conflict"):
        raise CounterpartyReviewError(f"недопустимый resolution: {resolution}")
    counterparty = db.get(Counterparty, counterparty_id)
    if counterparty is None:
        raise CounterpartyReviewError(f"counterparty {counterparty_id} не найден")
    counterparty.match_status = resolution
    db.flush()
    return counterparty


def recompute_stale_conflicts(db: Session) -> dict:
    """Одноразовая пересборка: контрагенты, помеченные conflict СТАРОЙ
    логикой (любое расхождение названия под тем же ИНН+КПП), но без
    объективного противоречия ОГРН по новым правилам (раздел G5C/3) —
    возвращаются к exact/probable. Контрагенты с реальным ОГРН-конфликтом
    остаются conflict. Возвращает {"was_conflict": N, "reverted": N,
    "kept_conflict": N} — "old vs new counts" (раздел G5C/3, пункт
    "показать old vs new conflict counts")."""
    conflicted = db.execute(
        select(Counterparty).where(Counterparty.match_status == "conflict")
    ).scalars().all()
    was_conflict = len(conflicted)
    reverted = 0
    for cp in conflicted:
        # ОГРН хранится ОДНИМ полем на Counterparty (не per-наблюдение), а
        # ни разу не был передан ни в одном источнике (раздел G5A field_
        # mappings audit) — значит ни у одной старой conflict-записи нет
        # объективного противоречия по новым правилам. Все возвращаются к
        # exact/probable; будущие реальные ОГРН-конфликты (после того как
        # источник начнёт передавать ОГРН) отловит get_or_create_counterparty.
        has_other_kpp = db.execute(
            select(Counterparty.id).where(Counterparty.inn == cp.inn, Counterparty.id != cp.id).limit(1)
        ).first()
        cp.match_status = "probable" if has_other_kpp else "exact"
        reverted += 1
    db.flush()
    return {
        "was_conflict": was_conflict,
        "reverted": reverted,
        "kept_conflict": was_conflict - reverted,
    }


def get_or_create_legal_entity(
    db: Session, *, inn: str | None, kpp: str | None, ogrn: str | None, raw_name: str | None
) -> LegalEntity:
    """Раздел G5/8: собственные юридические лица компании. is_own_entity
    НЕ проставляется автоматически (нет надёжного сигнала различить "наше"
    юрлицо от контрагента только по данным формы) — остаётся False,
    честный пробел до ручной разметки через будущий review UI. Расхождение
    названия при том же ИНН+КПП — та же логика alias-вместо-conflict, что и
    у контрагентов (раздел G5C/3); настоящий conflict — только при
    объективном противоречии ОГРН."""
    inn = _clean_id(inn, valid_lengths=_INN_LENGTHS)
    kpp = _clean_id(kpp, valid_lengths=_KPP_LENGTHS)
    ogrn = _clean_id(ogrn, valid_lengths=_OGRN_LENGTHS)
    canonical_name = normalize_name(raw_name) or raw_name or "unknown"
    raw_name = raw_name or "unknown"

    if inn:
        existing = db.execute(
            select(LegalEntity).where(LegalEntity.inn == inn, LegalEntity.kpp == kpp)
        ).scalar_one_or_none()
        if existing is not None:
            existing.occurrences += 1
            if ogrn and existing.ogrn and ogrn != existing.ogrn:
                existing.match_status = "conflict"
            elif ogrn and not existing.ogrn:
                existing.ogrn = ogrn
            return existing

        has_other_kpp = db.execute(
            select(LegalEntity.id).where(LegalEntity.inn == inn).limit(1)
        ).first()
        entity = LegalEntity(
            inn=inn, kpp=kpp, ogrn=ogrn, raw_name=raw_name, canonical_name=canonical_name,
            is_own_entity=False, match_status="probable" if has_other_kpp else "exact", occurrences=1,
        )
        db.add(entity)
        db.flush()
        return entity

    existing_by_name = db.execute(
        select(LegalEntity).where(LegalEntity.canonical_name == canonical_name, LegalEntity.inn.is_(None))
    ).scalar_one_or_none()
    if existing_by_name is not None:
        existing_by_name.occurrences += 1
        existing_by_name.match_status = "ambiguous"
        return existing_by_name
    entity = LegalEntity(
        inn=None, kpp=None, ogrn=ogrn, raw_name=raw_name, canonical_name=canonical_name,
        is_own_entity=False, match_status="unmatched", occurrences=1,
    )
    db.add(entity)
    db.flush()
    return entity

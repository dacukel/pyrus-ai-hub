"""Этап G5, раздел 7 (+ пересмотр G5C/3): контрагенты — exact/probable/
ambiguous/unmatched/conflict, ключ ИНН(+КПП), НЕ объединяет по названию без
ИНН. Расхождение названия при том же ИНН+КПП — alias, не conflict (раздел
G5C/3, пересмотр 2026-08-25)."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.canonical import CounterpartyAlias
from app.services.canonical.counterparty_matching import (
    CounterpartyReviewError,
    get_or_create_counterparty,
    get_or_create_legal_entity,
    normalize_name,
    recompute_stale_conflicts,
    resolve_counterparty_conflict,
)


def test_exact_match_same_inn_and_kpp(db_session: Session) -> None:
    first = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Ромашка"')
    second = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Ромашка"')
    assert first.id == second.id
    assert second.occurrences == 2
    assert first.match_status == "exact"


def test_probable_match_same_inn_different_kpp(db_session: Session) -> None:
    first = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name="Филиал 1")
    second = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name="Филиал 2")
    assert first.id != second.id
    assert second.match_status == "probable"


def test_unmatched_without_inn(db_session: Session) -> None:
    cp = get_or_create_counterparty(db_session, inn=None, kpp=None, ogrn=None, raw_name="Неизвестная организация XYZ")
    assert cp.match_status == "unmatched"
    assert cp.inn is None


def test_ambiguous_repeated_name_without_inn(db_session: Session) -> None:
    first = get_or_create_counterparty(db_session, inn=None, kpp=None, ogrn=None, raw_name="Организация без ИНН ABC")
    second = get_or_create_counterparty(db_session, inn=None, kpp=None, ogrn=None, raw_name="Организация без ИНН ABC")
    assert first.id == second.id
    assert second.match_status == "ambiguous"


def test_does_not_merge_different_inn_same_name(db_session: Session) -> None:
    first = get_or_create_counterparty(db_session, inn="7000000001", kpp=None, ogrn=None, raw_name="Одинаковое название")
    second = get_or_create_counterparty(db_session, inn="7000000001", kpp=None, ogrn=None, raw_name="Одинаковое название")
    assert first.id != second.id


def test_normalize_name_strips_legal_form_prefix() -> None:
    assert normalize_name('ООО "Ромашка"') == "ромашка"
    assert normalize_name("Обычное Название") == "обычное название"


def test_legal_entity_matching_by_inn(db_session: Session) -> None:
    first = get_or_create_legal_entity(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Наша Компания"')
    second = get_or_create_legal_entity(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Наша Компания"')
    assert first.id == second.id
    assert first.is_own_entity is False  # честный пробел — не проставляется автоматически


def test_counterparty_name_variant_same_inn_kpp_is_alias_not_conflict(db_session: Session) -> None:
    """Пересмотр G5C/3: разное написание названия под тем же ИНН+КПП —
    name_alias, НЕ conflict (было conflict до пересмотра 2026-08-25)."""
    first = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Альфа"')
    assert first.match_status == "exact"
    second = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО «Альфа»  ')
    assert first.id == second.id
    assert second.match_status == "exact"  # НЕ conflict


def test_counterparty_suffix_legal_form_normalizes_same_as_prefix(db_session: Session) -> None:
    """Раздел G5C/3, пример из мастер-промпта: 'ООО Ромашка' / 'Ромашка,
    ООО' — варианты одной сущности, normalize_name должен сворачивать ОБА
    (было: только префиксная форма распознавалась, суффиксная — нет)."""
    assert normalize_name('ООО "Вектор"') == normalize_name("Вектор ООО") == "вектор"
    assert normalize_name("Ромашка, ООО") == normalize_name('ООО "Ромашка"') == "ромашка"


def test_counterparty_alias_recorded_with_occurrences(db_session: Session) -> None:
    cp1 = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Вектор"')
    # Настоящий вариант написания (не сворачивается к тому же canonical_name,
    # т.к. не является организационно-правовой формой) — должен создать
    # отдельную alias-запись и увеличивать occurrences при повторе.
    get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name="Вектор-Плюс")
    get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name="Вектор-Плюс")

    aliases = db_session.execute(
        select(CounterpartyAlias).where(CounterpartyAlias.counterparty_id == cp1.id)
    ).scalars().all()
    normalized_names = {a.normalized_name for a in aliases}
    assert "вектор" in normalized_names
    assert "вектор-плюс" in normalized_names
    plus_alias = next(a for a in aliases if a.normalized_name == "вектор-плюс")
    assert plus_alias.occurrences == 2


def test_counterparty_genuine_conflict_on_ogrn_mismatch(db_session: Session) -> None:
    """Настоящий conflict — объективное противоречие ОГРН при том же ИНН+КПП."""
    first = get_or_create_counterparty(
        db_session, inn="7000000001", kpp="7000000001", ogrn="7000000001", raw_name='ООО "Сигма"'
    )
    assert first.match_status == "exact"
    second = get_or_create_counterparty(
        db_session, inn="7000000001", kpp="7000000001", ogrn="7000000001", raw_name='ООО "Сигма"'
    )
    assert first.id == second.id
    assert second.match_status == "conflict"


def test_resolve_counterparty_conflict_manual_downgrade(db_session: Session) -> None:
    first = get_or_create_counterparty(
        db_session, inn="7000000001", kpp="7000000001", ogrn="7000000001", raw_name="X"
    )
    get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn="7000000001", raw_name="X")
    assert first.match_status == "conflict"

    resolved = resolve_counterparty_conflict(
        db_session, counterparty_id=first.id, resolution="exact", reviewed_by="owner", comment="проверено вручную"
    )
    assert resolved.match_status == "exact"


def test_resolve_counterparty_conflict_rejects_invalid_resolution(db_session: Session) -> None:
    cp = get_or_create_counterparty(db_session, inn="7000000001", kpp=None, ogrn=None, raw_name="Y")
    try:
        resolve_counterparty_conflict(
            db_session, counterparty_id=cp.id, resolution="not_a_status", reviewed_by="owner"
        )
        raise AssertionError("должно было вызвать CounterpartyReviewError")
    except CounterpartyReviewError:
        pass


def test_recompute_stale_conflicts_reverts_name_only_conflicts(db_session: Session) -> None:
    # Симулируем СТАРУЮ буквенную запись conflict (без реального ОГРН-
    # противоречия) — recompute_stale_conflicts должен её пересчитать назад.
    cp = get_or_create_counterparty(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name="Z")
    cp.match_status = "conflict"
    db_session.flush()

    result = recompute_stale_conflicts(db_session)
    assert result["was_conflict"] >= 1
    assert result["reverted"] >= 1
    db_session.refresh(cp)
    assert cp.match_status == "exact"


def test_legal_entity_no_conflict_on_name_only_difference(db_session: Session) -> None:
    first = get_or_create_legal_entity(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Гамма"')
    assert first.match_status == "exact"
    second = get_or_create_legal_entity(db_session, inn="7000000001", kpp="7000000001", ogrn=None, raw_name='ООО "Дельта"')
    assert first.id == second.id
    assert second.match_status == "exact"  # НЕ conflict — просто нет ОГРН-противоречия


def test_legal_entity_genuine_conflict_on_ogrn_mismatch(db_session: Session) -> None:
    first = get_or_create_legal_entity(
        db_session, inn="7000000001", kpp="7000000001", ogrn="7000000001", raw_name="LE1"
    )
    second = get_or_create_legal_entity(
        db_session, inn="7000000001", kpp="7000000001", ogrn="7000000001", raw_name="LE1"
    )
    assert first.id == second.id
    assert second.match_status == "conflict"

"""Этап G5B, раздел 2: catalog_field_mappings review workflow — verified/
probable используют выбранную reviewer'ом колонку, pending/ambiguous/
incorrect используют запасную эвристику для отображения (но вызывающий код
сам решает не включать их в подтверждённые витрины)."""

from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import CatalogFieldMapping
from app.db.models.source import PyrusSource
from app.services.canonical.catalog_mappings import extract_catalog_aware_text, is_catalog_shape


def _make_source(db: Session) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id="99001", name="Каталог-тест", source_type=SourceType.FORM,
        business_domain="Тест", enabled=True,
    )
    db.add(source)
    db.flush()
    return source


_LEGAL_ENTITY_RAW = {
    "item_id": 81052686,
    "item_ids": [81052686],
    "headers": ["Юр. лица плательщики", "ФИО Руководителя"],
    "values": ['ООО "СЕВЕРНЫЙ ЦВЕТ"', "Казаченко С.А."],
    "rows": [['ООО "СЕВЕРНЫЙ ЦВЕТ"', "Казаченко С.А."]],
}


def test_is_catalog_shape_detects_real_pyrus_structure() -> None:
    assert is_catalog_shape(_LEGAL_ENTITY_RAW) is True
    assert is_catalog_shape("текст") is False
    assert is_catalog_shape({"text": "x"}) is False


def test_non_catalog_value_is_always_verified(db_session: Session) -> None:
    text, status = extract_catalog_aware_text(
        db_session, source_id=1, pyrus_field_id=1, field_name="x", canonical_entity="legal_entity",
        raw_value="ООО Ромашка",
    )
    assert text == "ООО Ромашка"
    assert status == "verified"


def test_first_extraction_creates_pending_review_mapping(db_session: Session) -> None:
    source = _make_source(db_session)
    text, status = extract_catalog_aware_text(
        db_session, source_id=source.id, pyrus_field_id=9, field_name="Юр. лицо",
        canonical_entity="legal_entity", raw_value=_LEGAL_ENTITY_RAW,
    )
    assert status == "pending_review"
    assert text == 'ООО "СЕВЕРНЫЙ ЦВЕТ"'  # эвристика "первое непустое" пока не проверено

    mapping = db_session.query(CatalogFieldMapping).filter_by(source_id=source.id, pyrus_field_id=9).one()
    assert mapping.review_status == "pending_review"
    assert mapping.headers == ["Юр. лица плательщики", "ФИО Руководителя"]
    assert mapping.occurrences == 1


def test_verified_mapping_uses_reviewed_column(db_session: Session) -> None:
    source = _make_source(db_session)
    extract_catalog_aware_text(
        db_session, source_id=source.id, pyrus_field_id=9, field_name="Юр. лицо",
        canonical_entity="legal_entity", raw_value=_LEGAL_ENTITY_RAW,
    )
    mapping = db_session.query(CatalogFieldMapping).filter_by(source_id=source.id, pyrus_field_id=9).one()
    # Ручная проверка: подтверждаем колонку 1 (ФИО Руководителя) как верную —
    # проверяем, что резолвер уважает выбор проверяющего, а не эвристику.
    mapping.review_status = "verified"
    mapping.canonical_value_column = 1
    db_session.flush()

    text, status = extract_catalog_aware_text(
        db_session, source_id=source.id, pyrus_field_id=9, field_name="Юр. лицо",
        canonical_entity="legal_entity", raw_value=_LEGAL_ENTITY_RAW,
    )
    assert status == "verified"
    assert text == "Казаченко С.А."


def test_occurrences_increment_on_repeat(db_session: Session) -> None:
    source = _make_source(db_session)
    for _ in range(3):
        extract_catalog_aware_text(
            db_session, source_id=source.id, pyrus_field_id=9, field_name="Юр. лицо",
            canonical_entity="legal_entity", raw_value=_LEGAL_ENTITY_RAW,
        )
    mapping = db_session.query(CatalogFieldMapping).filter_by(source_id=source.id, pyrus_field_id=9).one()
    assert mapping.occurrences == 3

"""Этап G3, раздел G3B-6/19: сохранение обнаруженных canonical field mappings."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.field_mapping import FieldMapping
from app.db.models.source import PyrusSource
from app.services.field_mapping import DetectedFieldMapping, persist_field_mappings


def _source(db: Session) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(form_id), name="Mapping test", enabled=True,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return source


def test_persist_creates_new_mappings(db_session: Session) -> None:
    source = _source(db_session)
    mappings = [
        DetectedFieldMapping(1, "ИНН", "text", "counterparty_inn", "direct", "len(value) in (10, 12)"),
        DetectedFieldMapping(2, "Сумма", "money", "amount", "money.amount", None),
    ]
    saved = persist_field_mappings(db_session, source.id, mappings)
    assert saved == 2

    rows = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id)
    ).scalars().all()
    assert len(rows) == 2
    assert {r.canonical_field for r in rows} == {"counterparty_inn", "amount"}
    assert all(r.review_status == "auto_detected" for r in rows)


def test_persist_is_idempotent_updates_not_duplicates(db_session: Session) -> None:
    source = _source(db_session)
    mapping = DetectedFieldMapping(1, "ИНН", "text", "counterparty_inn", "direct", None)
    persist_field_mappings(db_session, source.id, [mapping])
    persist_field_mappings(db_session, source.id, [mapping])

    rows = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id)
    ).scalars().all()
    assert len(rows) == 1


def test_persist_updates_changed_field_name_on_rerun(db_session: Session) -> None:
    source = _source(db_session)
    persist_field_mappings(
        db_session, source.id,
        [DetectedFieldMapping(1, "Старое имя", "text", "counterparty_inn", "direct", None)],
    )
    persist_field_mappings(
        db_session, source.id,
        [DetectedFieldMapping(1, "Новое имя", "text", "counterparty_inn", "direct", None)],
    )

    row = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id)
    ).scalar_one()
    assert row.pyrus_field_name == "Новое имя"


def test_persist_removes_stale_auto_detected_mapping_no_longer_matched(db_session: Session) -> None:
    """GATE C: живой найденный баг — поле, ошибочно сматченное на более
    ранней (менее строгой) версии _match(), больше не появляется в
    mappings при повторном запуске detect-field-mappings, но старая
    запись оставалась в БД навсегда без cleanup."""
    source = _source(db_session)
    persist_field_mappings(
        db_session, source.id,
        [
            DetectedFieldMapping(1, "ИНН", "text", "counterparty_inn", "direct", None),
            DetectedFieldMapping(2, "Ложное совпадение", "text", "counterparty", "direct", None),
        ],
    )
    # Повторный запуск: поле 2 больше не детектится (напр. после фикса regex).
    persist_field_mappings(
        db_session, source.id,
        [DetectedFieldMapping(1, "ИНН", "text", "counterparty_inn", "direct", None)],
    )

    rows = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id)
    ).scalars().all()
    assert {r.pyrus_field_id for r in rows} == {1}


def test_persist_never_deletes_confirmed_mapping(db_session: Session) -> None:
    """Ручное подтверждение человеком (review_status="confirmed") должно
    пережить отсутствие поля в результатах detect-field-mappings —
    cleanup затрагивает только auto_detected."""
    source = _source(db_session)
    persist_field_mappings(
        db_session, source.id,
        [DetectedFieldMapping(1, "ИНН", "text", "counterparty_inn", "direct", None)],
    )
    confirmed_row = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id, FieldMapping.pyrus_field_id == 1)
    ).scalar_one()
    confirmed_row.review_status = "confirmed"
    db_session.commit()

    # Повторный запуск без поля 1 в результатах — не должен удалить confirmed-запись.
    persist_field_mappings(db_session, source.id, [])

    rows = db_session.execute(
        select(FieldMapping).where(FieldMapping.source_id == source.id)
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].review_status == "confirmed"

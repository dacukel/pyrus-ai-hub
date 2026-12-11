"""Этап G5-финал, раздел 7-8: read-only аудит financial_table_mappings —
table_signature, header detection, review workflow. НЕ проверяет финансовые
значения (раздел 8: "не выводи финансовые значения в отчёт")."""

import pytest
from sqlalchemy.orm import Session

from app.services.canonical.financial_table_audit import (
    _guess_column_roles,
    compute_table_signature,
)
from app.services.canonical.financial_table_mappings import (
    FinancialTableMappingError,
    review_financial_table_mapping,
)


def test_table_signature_normalizes_numbers_in_sheet_name() -> None:
    sig1 = compute_table_signature(5, "Лист1", 8)
    sig2 = compute_table_signature(5, "Лист2", 8)
    assert sig1 == sig2  # номер листа не должен создавать отдельную сигнатуру


def test_table_signature_differs_by_source() -> None:
    sig1 = compute_table_signature(5, "Лист1", 8)
    sig2 = compute_table_signature(6, "Лист1", 8)
    assert sig1 != sig2


def test_table_signature_differs_by_column_count() -> None:
    sig1 = compute_table_signature(5, "Лист1", 8)
    sig2 = compute_table_signature(5, "Лист1", 12)
    assert sig1 != sig2


def test_guess_column_roles_recognizes_amount_header() -> None:
    guesses = _guess_column_roles([(0, "№"), (1, "Контрагент"), (2, "Сумма к оплате"), (3, "Дата")])
    assert guesses.get("amount") == 2


def test_guess_column_roles_recognizes_currency_header() -> None:
    guesses = _guess_column_roles([(0, "Сумма"), (1, "Валюта")])
    assert guesses.get("currency") == 1


def test_guess_column_roles_empty_for_unrelated_headers() -> None:
    """table_id=31 из живого аудита — трудовой договор, не финансовая
    таблица; заголовки не должны давать ложных срабатываний."""
    guesses = _guess_column_roles([(0, "Дополнительное соглашение № 3")])
    assert "amount" not in guesses


def test_guess_column_roles_returns_real_column_index_not_list_position() -> None:
    """Регрессия на реальный баг (table_id=45, живой аудит 2026-08-25):
    column_index в document_cells не всегда 0-индексирован с начала без
    пропусков (эта таблица начиналась с column_index=1). Если бы
    _guess_column_roles использовала позицию в списке, а не настоящий
    column_index, mapping получил бы неверную колонку — именно это
    произошло с первой версией audit'а и было найдено при controlled
    reconciliation (coverage=0%, раздел 9)."""
    headers = [(1, "Наименование объекта"), (2, "Контрагент"), (3, "Вид услуги"), (4, "Регулярность"), (5, "Сумма"), (6, "№ и дата Договора")]
    guesses = _guess_column_roles(headers)
    assert guesses["amount"] == 5  # настоящий column_index, НЕ позиция в списке (была бы 4)
    assert guesses["counterparty"] == 2


def test_review_requires_amount_column_for_verified(db_session: Session) -> None:
    from app.db.models.canonical import FinancialTableMapping

    mapping = FinancialTableMapping(
        table_signature="test:sig:5", review_status="pending_review",
        evidence={}, sample_table_ids=[], table_count=1,
    )
    db_session.add(mapping)
    db_session.flush()

    with pytest.raises(FinancialTableMappingError):
        review_financial_table_mapping(
            db_session, mapping_id=mapping.id, status="verified", reviewed_by="owner",
        )


def test_review_verified_with_amount_column_succeeds(db_session: Session) -> None:
    from app.db.models.canonical import FinancialTableMapping

    mapping = FinancialTableMapping(
        table_signature="test:sig:6", review_status="pending_review",
        evidence={}, sample_table_ids=[], table_count=1,
    )
    db_session.add(mapping)
    db_session.flush()

    reviewed = review_financial_table_mapping(
        db_session, mapping_id=mapping.id, status="verified", reviewed_by="owner", amount_column=2,
    )
    assert reviewed.review_status == "verified"
    assert reviewed.amount_column == 2


def test_review_rejects_invalid_status(db_session: Session) -> None:
    from app.db.models.canonical import FinancialTableMapping

    mapping = FinancialTableMapping(
        table_signature="test:sig:7", review_status="pending_review",
        evidence={}, sample_table_ids=[], table_count=1,
    )
    db_session.add(mapping)
    db_session.flush()

    with pytest.raises(FinancialTableMappingError):
        review_financial_table_mapping(
            db_session, mapping_id=mapping.id, status="not_a_real_status", reviewed_by="owner",
        )


def test_review_not_applicable_does_not_require_amount_column(db_session: Session) -> None:
    """table_id=31 сценарий — трудовой договор, не финансовый реестр,
    можно пометить not_applicable без назначения колонок."""
    from app.db.models.canonical import FinancialTableMapping

    mapping = FinancialTableMapping(
        table_signature="test:sig:8", review_status="pending_review",
        evidence={}, sample_table_ids=[], table_count=1,
    )
    db_session.add(mapping)
    db_session.flush()

    reviewed = review_financial_table_mapping(
        db_session, mapping_id=mapping.id, status="not_applicable", reviewed_by="owner",
        comment="Трудовой договор, не финансовый реестр",
    )
    assert reviewed.review_status == "not_applicable"

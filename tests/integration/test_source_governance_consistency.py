"""Раздел 4 мастер-промпта Этапа G2: явный тест консистентности счётчиков
источников — total должен точно совпадать с суммой governance_status."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.enums import Sensitivity, SourceGovernanceStatus
from app.db.models.source import PyrusSource


def test_governance_status_counts_sum_to_total(db_session: Session) -> None:
    total = db_session.execute(select(func.count()).select_from(PyrusSource)).scalar_one()
    by_status = dict(
        db_session.execute(
            select(PyrusSource.governance_status, func.count()).group_by(PyrusSource.governance_status)
        ).all()
    )
    assert sum(by_status.values()) == total
    assert set(by_status.keys()) <= set(SourceGovernanceStatus)


def test_sensitivity_counts_sum_to_total(db_session: Session) -> None:
    """Этап G3, раздел 2: в отчёте G2 распределение sensitivity (51/24/23/9)
    было ошибочно подписано «по 90 аудированным», хотя фактически считалось
    по всем 107 (17 неаудированных источников несут значение по умолчанию
    INTERNAL). Явный тест на сумму фиксирует scope и не даёт снова разойтись
    числу в отчёте с реальным SQL-запросом."""
    total = db_session.execute(select(func.count()).select_from(PyrusSource)).scalar_one()
    by_sensitivity = dict(
        db_session.execute(
            select(PyrusSource.sensitivity, func.count()).group_by(PyrusSource.sensitivity)
        ).all()
    )
    assert sum(by_sensitivity.values()) == total
    assert set(by_sensitivity.keys()) <= set(Sensitivity)


def test_domain_defined_plus_undefined_equals_total(db_session: Session) -> None:
    total = db_session.execute(select(func.count()).select_from(PyrusSource)).scalar_one()
    with_domain = db_session.execute(
        select(func.count()).select_from(PyrusSource).where(PyrusSource.business_domain.is_not(None))
    ).scalar_one()
    without_domain = db_session.execute(
        select(func.count()).select_from(PyrusSource).where(PyrusSource.business_domain.is_(None))
    ).scalar_one()
    assert with_domain + without_domain == total

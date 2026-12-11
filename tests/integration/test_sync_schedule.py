"""Этап G3, раздел G3B-14/19: группировка источников по tier для
staggered-расписания. Только APPROVED_ACTIVE+enabled; pending_review не
трогается расписанием."""

import uuid

from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.source import PyrusSource
from app.services.sync.schedule import sources_for_tier


def _source(
    db: Session, *, domain: str | None, governance: SourceGovernanceStatus, enabled: bool = True
) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(form_id), name=f"tier-test-{form_id}",
        enabled=enabled, business_domain=domain, governance_status=governance,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return source


def test_critical_tier_includes_it_and_emergency_domains(db_session: Session) -> None:
    it_source = _source(
        db_session, domain="Пример формы / IT",
        governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    fire_source = _source(
        db_session, domain="Пожарная безопасность",
        governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    unrelated = _source(
        db_session, domain="Финансы и платежи", governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )

    result_ids = {s.id for s in sources_for_tier(db_session, "critical")}
    assert it_source.id in result_ids
    assert fire_source.id in result_ids
    assert unrelated.id not in result_ids


def test_wave4_tier_includes_finance_domains(db_session: Session) -> None:
    finance = _source(
        db_session, domain="Финансы и платежи", governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    result_ids = {s.id for s in sources_for_tier(db_session, "wave4")}
    assert finance.id in result_ids


def test_pending_review_sources_are_never_scheduled(db_session: Session) -> None:
    pending = _source(
        db_session, domain="Финансы и платежи", governance=SourceGovernanceStatus.PENDING_REVIEW,
    )
    for tier in ("critical", "leadership", "wave3", "wave4", "low_activity"):
        result_ids = {s.id for s in sources_for_tier(db_session, tier)}
        assert pending.id not in result_ids


def test_disabled_sources_are_never_scheduled(db_session: Session) -> None:
    disabled = _source(
        db_session, domain="Финансы и платежи",
        governance=SourceGovernanceStatus.APPROVED_ACTIVE, enabled=False,
    )
    result_ids = {s.id for s in sources_for_tier(db_session, "wave4")}
    assert disabled.id not in result_ids


def test_low_activity_tier_catches_unclassified_domains(db_session: Session) -> None:
    hrm = _source(
        db_session, domain="Управление персоналом / Pyrus HRM",
        governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    no_domain = _source(
        db_session, domain=None, governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    result_ids = {s.id for s in sources_for_tier(db_session, "low_activity")}
    assert hrm.id in result_ids
    assert no_domain.id in result_ids


def test_low_activity_tier_excludes_named_tier_domains(db_session: Session) -> None:
    finance = _source(
        db_session, domain="Финансы и платежи", governance=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    result_ids = {s.id for s in sources_for_tier(db_session, "low_activity")}
    assert finance.id not in result_ids

"""Этап G5: простые dimension-справочники — business_domains (из реальных
PyrusSource.business_domain, Этап G1) и departments (из значений полей
формы, нормализация регистра/пробелов, без выдумывания иерархии)."""

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.canonical import BusinessDomain, Department
from app.db.models.source import PyrusSource


def sync_business_domains(db: Session) -> int:
    """Раздел G5/5: пересчитывает business_domains из РЕАЛЬНЫХ значений
    PyrusSource.business_domain (не выдумывает новые домены)."""
    rows = db.execute(
        select(PyrusSource.business_domain, PyrusSource.id).where(PyrusSource.business_domain.is_not(None))
    ).all()
    counts: dict[str, int] = {}
    for domain, _source_id in rows:
        counts[domain] = counts.get(domain, 0) + 1

    synced = 0
    for name, count in counts.items():
        existing = db.execute(select(BusinessDomain).where(BusinessDomain.name == name)).scalar_one_or_none()
        if existing is None:
            db.add(BusinessDomain(name=name, source_count=count))
        else:
            existing.source_count = count
        synced += 1
    db.flush()
    return synced


def get_business_domain_id(db: Session, name: str | None) -> int | None:
    if not name:
        return None
    domain = db.execute(select(BusinessDomain).where(BusinessDomain.name == name)).scalar_one_or_none()
    return domain.id if domain else None


_WHITESPACE_RE = re.compile(r"\s+")


def normalize_department_name(raw_name: str) -> str:
    return _WHITESPACE_RE.sub(" ", raw_name.strip()).strip()


def get_or_create_department(db: Session, raw_name: str | None) -> Department | None:
    if not raw_name or not raw_name.strip():
        return None
    canonical = normalize_department_name(raw_name)
    existing = db.execute(select(Department).where(Department.raw_name == raw_name)).scalar_one_or_none()
    if existing is not None:
        return existing
    department = Department(raw_name=raw_name, canonical_name=canonical)
    db.add(department)
    db.flush()
    return department

"""Продолжение Этапа G4, раздел 21: минимальная ролевая модель доступа к
документам. Создаёт ТОЛЬКО определения политик (DocumentAccessPolicy) —
НЕ назначает их ни одному документу автоматически (Document.access_policy
остаётся NULL везде, пока владелец не примет осознанное решение вручную —
раздел 25: "document_chat_visible=false по умолчанию... до проверки").

Роли — минимальный набор из раздела 21: owner, accounting, finance, legal,
hr, it, technical, auditor, плюс admin (полный технический доступ)."""

import dataclasses
import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import Sensitivity
from app.db.models.document import DocumentAccessPolicy


@dataclasses.dataclass(frozen=True)
class _PolicySpec:
    name: str
    description: str
    roles: list[str]
    min_sensitivity: Sensitivity


DEFAULT_POLICIES: list[_PolicySpec] = [
    _PolicySpec("owner_full", "Полный доступ владельца ко всем документам", ["owner", "admin"], Sensitivity.HIGHLY_RESTRICTED),
    _PolicySpec("admin_technical", "Технический администратор системы", ["admin"], Sensitivity.HIGHLY_RESTRICTED),
    _PolicySpec("accounting_financial", "Бухгалтерия: финансовые и учётные документы", ["accounting", "owner", "admin"], Sensitivity.RESTRICTED),
    _PolicySpec("finance_restricted", "Финансовый отдел: платежи, счета, бюджеты", ["finance", "owner", "admin"], Sensitivity.HIGHLY_RESTRICTED),
    _PolicySpec("legal_contracts", "Юридический отдел: договоры, судебные документы", ["legal", "owner", "admin"], Sensitivity.RESTRICTED),
    _PolicySpec("hr_personnel", "HR: кадровые документы (всегда highly_restricted)", ["hr", "owner", "admin"], Sensitivity.HIGHLY_RESTRICTED),
    _PolicySpec("it_operational", "IT: операционные и технические документы", ["it", "owner", "admin"], Sensitivity.CONFIDENTIAL),
    _PolicySpec("technical_internal", "Технический персонал: внутренние документы поддержки", ["technical", "owner", "admin"], Sensitivity.INTERNAL),
    _PolicySpec("auditor_readonly", "Аудитор: read-only обзор всех документов для проверки", ["auditor", "owner", "admin"], Sensitivity.HIGHLY_RESTRICTED),
]


def seed_default_access_policies(db: Session) -> dict[str, int]:
    created = 0
    updated = 0
    for spec in DEFAULT_POLICIES:
        existing = db.execute(
            select(DocumentAccessPolicy).where(DocumentAccessPolicy.name == spec.name)
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                DocumentAccessPolicy(
                    name=spec.name,
                    description=spec.description,
                    roles=spec.roles,
                    min_sensitivity=spec.min_sensitivity,
                    created_at=datetime.datetime.now(datetime.UTC),
                )
            )
            created += 1
        else:
            existing.description = spec.description
            existing.roles = spec.roles
            existing.min_sensitivity = spec.min_sensitivity
            updated += 1
    db.commit()
    return {"created": created, "updated": updated}

"""Классификация источников Pyrus при переходе к корпоративной
системе (раздел 4-6, 9 мастер-промпта Этапа G).

Это ПЕРВЫЙ, эвристический проход по названию формы — раздел 5 прямо
запрещает полагаться только на название для ФИНАЛЬНОЙ классификации.
Результат сохраняется в `business_domain`/`governance_status` как
рекомендация, требующая проверки (см. G1-отчёт), а не окончательное
решение. Единственное исключение — устаревшие формы (раздел 4): их
исключение по ключевым словам в названии — надёжный сигнал, финальный.
"""

import dataclasses
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceGovernanceStatus
from app.db.models.source import PyrusSource

# Раздел 4: явные маркеры устаревших/тестовых форм — надёжный сигнал для
# автоматического исключения (но не удаления — только смена статуса).
_DEPRECATED_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"не использовать",
        r"\[?архив\]?",
        r"\btest\b",
        r"\bdemo\b",
        r"\bold\b",
        r"старая версия",
        r"черновик",
        r"временная",
    ]
]

# Раздел 5: минимальные бизнес-домены. Порядок важен — более специфичные
# паттерны идут раньше общих, чтобы избежать ложных пересечений.
_DOMAIN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Пожарная безопасность", re.compile(r"пожарн", re.IGNORECASE)),
    ("Аварийные задачи", re.compile(r"аварийн", re.IGNORECASE)),
    ("Безопасность", re.compile(r"безопасност|чоп\b|охран", re.IGNORECASE)),
    ("Доверенности", re.compile(r"доверенност", re.IGNORECASE)),
    ("Юридический отдел", re.compile(r"юридич|\bсуд\b|исков", re.IGNORECASE)),
    ("Договоры", re.compile(r"договор", re.IGNORECASE)),
    ("Согласование счетов", re.compile(r"согласование счет|согласование счёт", re.IGNORECASE)),
    ("Закупки и текущие затраты", re.compile(r"закупк|текущих затрат", re.IGNORECASE)),
    ("Финансы и платежи", re.compile(r"платеж|платёж|\bоплат", re.IGNORECASE)),
    ("Бухгалтерия", re.compile(r"бухгалтер|налог|1с\b", re.IGNORECASE)),
    ("Основные средства", re.compile(r"основны[а-я]* средств|\bос\b.*(поступлен|перемещен|выбыти)", re.IGNORECASE)),
    ("Аренда и недвижимость", re.compile(r"аренд|недвижим", re.IGNORECASE)),
    ("Управление персоналом / Pyrus HRM", re.compile(
        r"\bhrm\b|кадр|сотрудник|отпуск|увольнени|вакан|собеседован|компетенц", re.IGNORECASE
    )),
    ("Секретариат", re.compile(r"секретар|корреспонденци|подпис", re.IGNORECASE)),
    ("Руководство и поручения", re.compile(r"поручени|руководител", re.IGNORECASE)),
    ("IT и сервис", re.compile(
        r"внутренняя поддержка|\bit\b|доступ|принтер|видеонаблюдени", re.IGNORECASE
    )),
    ("Технический отдел", re.compile(r"техническ|ремонт|smr|смр", re.IGNORECASE)),
]


@dataclasses.dataclass
class SourceClassification:
    source_id: int
    name: str
    is_deprecated: bool
    business_domain: str | None
    recommended_status: SourceGovernanceStatus


def classify_name(name: str) -> tuple[bool, str | None]:
    """Возвращает (is_deprecated, business_domain_guess)."""
    is_deprecated = any(p.search(name) for p in _DEPRECATED_PATTERNS)
    domain = next((label for label, pattern in _DOMAIN_PATTERNS if pattern.search(name)), None)
    return is_deprecated, domain


def classify_all_sources(
    db: Session, *, approved_source_ids: set[str] | None = None
) -> list[SourceClassification]:
    """Классифицирует источники без скрытой привязки к конкретному tenant.

    Новые источники получают ``pending_review`` и не включаются автоматически.
    Уже вручную утверждённые источники сохраняют свой статус при повторной
    классификации. ``approved_source_ids`` предназначен для явного, отдельно
    подтверждённого bootstrap-конфига конкретной установки.
    """
    approved_source_ids = approved_source_ids or set()
    sources = db.execute(select(PyrusSource).order_by(PyrusSource.id)).scalars().all()
    results: list[SourceClassification] = []

    for source in sources:
        is_deprecated, domain = classify_name(source.name)

        if is_deprecated:
            status = SourceGovernanceStatus.EXCLUDED_DEPRECATED
        elif source.pyrus_source_id in approved_source_ids and source.source_type.value == "form":
            status = SourceGovernanceStatus.APPROVED_ACTIVE
        elif source.governance_status in {
            SourceGovernanceStatus.APPROVED_ACTIVE,
            SourceGovernanceStatus.APPROVED_LOW_ACTIVITY,
        }:
            status = source.governance_status
        else:
            status = SourceGovernanceStatus.PENDING_REVIEW

        source.business_domain = domain
        source.governance_status = status
        results.append(
            SourceClassification(
                source_id=source.id,
                name=source.name,
                is_deprecated=is_deprecated,
                business_domain=domain,
                recommended_status=status,
            )
        )

    db.commit()
    return results

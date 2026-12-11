"""fix_governance_status_case

Revision ID: d84a2f0c9b17
Revises: c1d9a47f5e6b
Create Date: 2026-08-26 10:20:00

Исправление реальной ошибки, найденной сразу после применения
c1d9a47f5e6b (живая проверка SQL, не предположение): `Enum(...,
native_enum=False)` без `values_callable` хранит ИМЯ члена Python-enum
(например 'APPROVED_ACTIVE'), не `.value` ('approved_active') — так уже
хранились все ранее существовавшие строки (governance_status,
sensitivity). Миграция c1d9a47f5e6b по ошибке писала raw SQL со
значениями в нижнем регистре (`.value`-стиль) для новых строк —
результат: 23 новых approved_active-строки не совпадали по регистру с 28
существующими APPROVED_ACTIVE, из-за чего default_metrics_included
(фильтр по governance_status IN (...)) не сработал на исходные 28.
ORM-запросы (PyrusSource.governance_status == SourceGovernanceStatus.X)
тоже сравнивают с ИМЕНЕМ — lowercase-строки были бы невидимы для любого
ORM-фильтра. Исправляет регистр во всех строках, затронутых c1d9a47f5e6b,
для governance_status И sensitivity, затем пересчитывает
default_metrics_included по исправленным значениям."""
from collections.abc import Sequence

from alembic import op

revision: str = 'd84a2f0c9b17'
down_revision: str | None = 'c1d9a47f5e6b'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOWER_TO_UPPER_GOVERNANCE = {
    'excluded_empty': 'EXCLUDED_EMPTY',
    'excluded_archive': 'EXCLUDED_ARCHIVE',
    'approved_active': 'APPROVED_ACTIVE',
    'pending_business_review': 'PENDING_BUSINESS_REVIEW',
}


def upgrade() -> None:
    for lower, upper in _LOWER_TO_UPPER_GOVERNANCE.items():
        op.execute(f"UPDATE pyrus_sources SET governance_status = '{upper}' WHERE governance_status = '{lower}'")
    op.execute("UPDATE pyrus_sources SET sensitivity = 'RESTRICTED' WHERE sensitivity = 'restricted'")

    op.execute("""
        UPDATE pyrus_sources SET default_metrics_included = true
        WHERE governance_status IN ('APPROVED_ACTIVE', 'APPROVED_LOW_ACTIVITY')
          AND is_current = true AND is_test = false AND is_archive = false AND duplicate_of_id IS NULL
    """)
    op.execute("""
        UPDATE pyrus_sources SET default_metrics_included = false
        WHERE governance_status NOT IN ('APPROVED_ACTIVE', 'APPROVED_LOW_ACTIVITY')
           OR is_current = false OR is_test = true OR is_archive = true OR duplicate_of_id IS NOT NULL
    """)


def downgrade() -> None:
    for lower, upper in _LOWER_TO_UPPER_GOVERNANCE.items():
        op.execute(f"UPDATE pyrus_sources SET governance_status = '{lower}' WHERE governance_status = '{upper}'")

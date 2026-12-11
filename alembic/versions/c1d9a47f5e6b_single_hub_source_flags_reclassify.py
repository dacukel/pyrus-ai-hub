"""single_hub_source_flags_reclassify

Revision ID: c1d9a47f5e6b
Revises: b7e2f4a91c3d
Create Date: 2026-08-26 10:00:00

Этап "Единый Hub 1.0", разделы 4-8. Окончательное решение владельца по
триажу A/B/C/D из docs/PYRUS_SOURCE_CATALOG_FINAL.md (61 источник в
pending_review): RAW-синхронизация = все технически доступные источники,
OWNER-доступ = все технически доступные источники (read-only), AI-анализ
= все доступные бизнес-данные, ДЕФОЛТНЫЕ управленческие метрики = только
текущие каноничные источники без дублей/тестовых. Раздел 6: НЕ единый
`enabled`, а четыре независимых флага.

Схема: добавляет raw_sync_enabled/default_metrics_included/
owner_access_enabled/ai_analysis_enabled/raw_sync_status/is_current/
is_test/is_archive/duplicate_of_id/superseded_by_id/exclusion_reason.

Данные: применяет триаж категория A (12, excluded_empty) / B (13,
excluded_archive) / C (23, approved_active, включая пересмотр
чувствительности для HR/Безопасность/Юр.отдел) / D (13,
pending_business_review) — id-списки взяты дословно из
docs/PYRUS_SOURCE_CATALOG_FINAL.md. Также разрешает найденную ранее (Этап
G6.6) аномалию: id=85 "CRM" (категория A, был enabled=true вне
формального решения) — теперь корректно excluded_empty+enabled=false;
id=19 "C|G Контрагенты" (категория C) — теперь легитимно approved_active,
аномалии больше нет. Затем raw_sync_enabled/owner_access_enabled/
ai_analysis_enabled=true для ВСЕХ источников (кроме excluded_no_access,
которых пока нет) — это и есть решение владельца "raw sync независимо от
governance". default_metrics_included=true только для текущих
approved_active/approved_low_activity, не архив/не тест/без duplicate_of.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'c1d9a47f5e6b'
down_revision: str | None = 'b7e2f4a91c3d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATEGORY_A = (13, 78, 30, 102, 11, 85, 10, 103, 109, 9, 12, 57)
_CATEGORY_B = (15, 76, 90, 96, 89, 95, 62, 101, 104, 50, 53, 98, 14)
_CATEGORY_C = (83, 74, 100, 46, 58, 48, 47, 38, 32, 52, 110, 75, 93, 56, 35, 79, 41, 19, 40, 65, 87, 37, 6)
_CATEGORY_D = (34, 68, 72, 22, 20, 94, 26, 107, 49, 80, 42, 55, 66)
_CATEGORY_C_SENSITIVE = (74, 100, 32, 52, 110, 75, 41, 40, 65, 37, 6, 93, 35, 56)  # HR / Безопасность / Юр.отдел


def _ids(values: tuple[int, ...]) -> str:
    return ",".join(str(v) for v in values)


def upgrade() -> None:
    op.add_column('pyrus_sources', sa.Column('raw_sync_enabled', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('default_metrics_included', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('owner_access_enabled', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('ai_analysis_enabled', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('raw_sync_status', sa.String(length=32), server_default='not_started', nullable=False))
    op.add_column('pyrus_sources', sa.Column('is_current', sa.Boolean(), server_default=sa.true(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('is_test', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('is_archive', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('pyrus_sources', sa.Column('duplicate_of_id', sa.Integer(), nullable=True))
    op.add_column('pyrus_sources', sa.Column('superseded_by_id', sa.Integer(), nullable=True))
    op.add_column('pyrus_sources', sa.Column('exclusion_reason', sa.Text(), nullable=True))
    op.create_foreign_key(
        'fk_pyrus_sources_duplicate_of_id', 'pyrus_sources', 'pyrus_sources',
        ['duplicate_of_id'], ['id'], ondelete='SET NULL',
    )
    op.create_foreign_key(
        'fk_pyrus_sources_superseded_by_id', 'pyrus_sources', 'pyrus_sources',
        ['superseded_by_id'], ['id'], ondelete='SET NULL',
    )

    op.execute(f"""
        UPDATE pyrus_sources SET
            governance_status = 'excluded_empty', enabled = false, is_current = false,
            raw_sync_status = 'complete_empty',
            exclusion_reason = 'category A: 0 tasks at full historical scan (docs/PYRUS_SOURCE_CATALOG_FINAL.md)'
        WHERE id IN ({_ids(_CATEGORY_A)})
    """)
    op.execute(f"""
        UPDATE pyrus_sources SET
            governance_status = 'excluded_archive', enabled = false, is_current = false, is_archive = true,
            exclusion_reason = 'category B: stale >1y, low volume (docs/PYRUS_SOURCE_CATALOG_FINAL.md)'
        WHERE id IN ({_ids(_CATEGORY_B)})
    """)
    op.execute(f"""
        UPDATE pyrus_sources SET
            governance_status = 'approved_active', enabled = true, is_current = true
        WHERE id IN ({_ids(_CATEGORY_C)})
    """)
    op.execute(f"""
        UPDATE pyrus_sources SET sensitivity = 'restricted'
        WHERE id IN ({_ids(_CATEGORY_C_SENSITIVE)}) AND sensitivity = 'internal'
    """)
    op.execute(f"""
        UPDATE pyrus_sources SET
            governance_status = 'pending_business_review',
            exclusion_reason = 'category D: ambiguous signal, needs individual review (docs/PYRUS_SOURCE_CATALOG_FINAL.md)'
        WHERE id IN ({_ids(_CATEGORY_D)})
    """)
    op.execute("UPDATE pyrus_sources SET duplicate_of_id = 21, is_current = false WHERE id = 33")
    op.execute("UPDATE pyrus_sources SET duplicate_of_id = 8, is_current = false WHERE id = 60")
    op.execute("UPDATE pyrus_sources SET is_archive = true, is_current = false WHERE governance_status = 'excluded_deprecated'")
    op.execute("UPDATE pyrus_sources SET is_current = false WHERE governance_status = 'excluded_duplicate'")

    op.execute("""
        UPDATE pyrus_sources SET
            raw_sync_enabled = true, owner_access_enabled = true, ai_analysis_enabled = true
        WHERE governance_status != 'excluded_no_access'
    """)
    op.execute("""
        UPDATE pyrus_sources SET default_metrics_included = true
        WHERE governance_status IN ('approved_active', 'approved_low_activity')
          AND is_current = true AND is_test = false AND is_archive = false AND duplicate_of_id IS NULL
    """)


def downgrade() -> None:
    all_reclassified = _ids(_CATEGORY_A + _CATEGORY_B + _CATEGORY_C + _CATEGORY_D)
    op.execute(f"""
        UPDATE pyrus_sources SET
            governance_status = 'pending_review', enabled = false, is_current = true,
            is_archive = false, exclusion_reason = NULL, raw_sync_status = 'not_started'
        WHERE id IN ({all_reclassified})
    """)
    op.execute("UPDATE pyrus_sources SET duplicate_of_id = NULL, is_current = true WHERE id IN (33, 60)")
    op.drop_constraint('fk_pyrus_sources_superseded_by_id', 'pyrus_sources', type_='foreignkey')
    op.drop_constraint('fk_pyrus_sources_duplicate_of_id', 'pyrus_sources', type_='foreignkey')
    op.drop_column('pyrus_sources', 'exclusion_reason')
    op.drop_column('pyrus_sources', 'superseded_by_id')
    op.drop_column('pyrus_sources', 'duplicate_of_id')
    op.drop_column('pyrus_sources', 'is_archive')
    op.drop_column('pyrus_sources', 'is_test')
    op.drop_column('pyrus_sources', 'is_current')
    op.drop_column('pyrus_sources', 'raw_sync_status')
    op.drop_column('pyrus_sources', 'ai_analysis_enabled')
    op.drop_column('pyrus_sources', 'owner_access_enabled')
    op.drop_column('pyrus_sources', 'default_metrics_included')
    op.drop_column('pyrus_sources', 'raw_sync_enabled')

"""source governance fields (Stage G, G1)

Revision ID: a1f3c9d0e7b2
Revises: c3f1a9d2e6b4
Create Date: 2026-08-22 21:50:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'a1f3c9d0e7b2'
down_revision: str | None = 'c3f1a9d2e6b4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'pyrus_sources',
        sa.Column(
            'governance_status',
            sa.Enum(
                'DISCOVERED', 'PENDING_REVIEW', 'APPROVED_ACTIVE',
                'EXCLUDED_DEPRECATED', 'EXCLUDED_SENSITIVE', 'SYNCING', 'READY', 'ERROR',
                name='source_governance_status', native_enum=False,
            ),
            nullable=False,
            server_default='DISCOVERED',
        ),
    )
    op.add_column('pyrus_sources', sa.Column('business_domain', sa.String(length=128), nullable=True))
    op.add_column(
        'pyrus_sources',
        sa.Column('task_count_cached', sa.Integer(), nullable=False, server_default='0'),
    )
    op.add_column(
        'pyrus_sources', sa.Column('last_activity_at', sa.DateTime(timezone=True), nullable=True)
    )

    # Расширение существующего sensitivity enum (native_enum=False -> VARCHAR,
    # новое значение не требует ALTER TYPE, только допустимо на уровне приложения).


def downgrade() -> None:
    op.drop_column('pyrus_sources', 'last_activity_at')
    op.drop_column('pyrus_sources', 'task_count_cached')
    op.drop_column('pyrus_sources', 'business_domain')
    op.drop_column('pyrus_sources', 'governance_status')

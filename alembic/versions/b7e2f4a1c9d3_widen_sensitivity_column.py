"""widen pyrus_sources.sensitivity for HIGHLY_RESTRICTED (Stage G2)

Revision ID: b7e2f4a1c9d3
Revises: a1f3c9d0e7b2
Create Date: 2026-08-22 22:10:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'b7e2f4a1c9d3'
down_revision: str | None = 'a1f3c9d0e7b2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # VARCHAR(12) был достаточен для исходных PUBLIC/INTERNAL/CONFIDENTIAL/
    # RESTRICTED (Этап A), но не для HIGHLY_RESTRICTED (18 символов),
    # добавленного на Этапе F — обнаружено live-тестом G2A
    # (psycopg.errors.StringDataRightTruncation).
    op.alter_column(
        'pyrus_sources', 'sensitivity',
        existing_type=sa.String(length=12),
        type_=sa.String(length=32),
        existing_nullable=False,
    )
    # governance_status уже помещается (VARCHAR(19) >= 19 символов у самого
    # длинного текущего члена), но защитно расширяем сразу же той же
    # логикой, чтобы не наступить на эту же ошибку при следующем члене enum.
    op.alter_column(
        'pyrus_sources', 'governance_status',
        existing_type=sa.String(length=19),
        type_=sa.String(length=32),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        'pyrus_sources', 'governance_status',
        existing_type=sa.String(length=32),
        type_=sa.String(length=19),
        existing_nullable=False,
    )
    op.alter_column(
        'pyrus_sources', 'sensitivity',
        existing_type=sa.String(length=32),
        type_=sa.String(length=12),
        existing_nullable=False,
    )

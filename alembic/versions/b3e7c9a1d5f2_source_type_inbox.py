"""widen pyrus_sources.source_type for INBOX (Этап G3, раздел G3B-9)

Revision ID: b3e7c9a1d5f2
Revises: a9d2e6c3f1b8
Create Date: 2026-08-23 13:25:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'b3e7c9a1d5f2'
down_revision: str | None = 'a9d2e6c3f1b8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        'pyrus_sources', 'source_type',
        existing_type=sa.String(length=6),
        type_=sa.String(length=16),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        'pyrus_sources', 'source_type',
        existing_type=sa.String(length=16),
        type_=sa.String(length=6),
        existing_nullable=False,
    )

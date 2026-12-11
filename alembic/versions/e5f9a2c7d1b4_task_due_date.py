"""add pyrus_tasks.due_date (Этап G3, раздел G3B-7)

Revision ID: e5f9a2c7d1b4
Revises: d4c8e1f6a9b7
Create Date: 2026-08-23 06:35:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'e5f9a2c7d1b4'
down_revision: str | None = 'd4c8e1f6a9b7'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'pyrus_tasks',
        sa.Column('due_date', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('pyrus_tasks', 'due_date')

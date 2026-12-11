"""add pyrus_comments.encrypted_text (Этап G3, раздел G3B-1)

Revision ID: d4c8e1f6a9b7
Revises: b7e2f4a1c9d3
Create Date: 2026-08-23 06:05:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'd4c8e1f6a9b7'
down_revision: str | None = 'b7e2f4a1c9d3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'pyrus_comments',
        sa.Column('encrypted_text', sa.LargeBinary(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('pyrus_comments', 'encrypted_text')

"""add sync_runs.last_heartbeat_at + queued/stalled status (Этап G3, раздел G3B-5)

Revision ID: f7a3b6d2e8c1
Revises: e5f9a2c7d1b4
Create Date: 2026-08-23 07:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'f7a3b6d2e8c1'
down_revision: str | None = 'e5f9a2c7d1b4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'sync_runs',
        sa.Column('last_heartbeat_at', sa.DateTime(timezone=True), nullable=True),
    )
    # QUEUED(6)/STALLED(7) умещаются в существующий VARCHAR(7), но защитно
    # расширяем сразу (тот же класс бага, что StringDataRightTruncation на
    # sensitivity, Этап G2) — явная длина в модели теперь length=16.
    op.alter_column(
        'sync_runs', 'status',
        existing_type=sa.String(length=7),
        type_=sa.String(length=16),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        'sync_runs', 'status',
        existing_type=sa.String(length=16),
        type_=sa.String(length=7),
        existing_nullable=False,
    )
    op.drop_column('sync_runs', 'last_heartbeat_at')

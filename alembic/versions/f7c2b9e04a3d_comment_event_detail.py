"""comment_event_detail

Revision ID: f7c2b9e04a3d
Revises: e5a8c3f21d94
Create Date: 2026-08-26 12:00:00

GATE C, раздел 5 (timeline): pyrus_comments раньше классифицировал
approval/reassignment события (event_type), но терял их СОДЕРЖАНИЕ —
approval_choice (approved/rejected/...) и reassigned_to (кому
переназначена задача) использовались только для классификации в
app/services/normalization.py::classify_comment_event_type, само значение
никуда не сохранялось. Добавляет event_detail (JSONB, nullable) —
структурная деталь события, тот же принцип открытого хранения, что
author_ref (не текст комментария, не зависит от sensitivity источника)."""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'f7c2b9e04a3d'
down_revision: str | None = 'e5a8c3f21d94'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('pyrus_comments', sa.Column('event_detail', postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column('pyrus_comments', 'event_detail')

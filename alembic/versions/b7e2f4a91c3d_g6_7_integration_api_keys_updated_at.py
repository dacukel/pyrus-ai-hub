"""g6_7_integration_api_keys_updated_at

Revision ID: b7e2f4a91c3d
Revises: a3f9c1d84e2b
Create Date: 2026-08-25 16:45:00

Исправление: предыдущая миграция (a3f9c1d84e2b) не создала updated_at —
IntegrationApiKey наследует TimestampMixin (created_at + updated_at), но
миграция объявляла только created_at вручную. Найдено живым тестом
(UndefinedColumn: integration_api_keys.updated_at)."""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'b7e2f4a91c3d'
down_revision: str | None = 'a3f9c1d84e2b'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'integration_api_keys',
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('integration_api_keys', 'updated_at')

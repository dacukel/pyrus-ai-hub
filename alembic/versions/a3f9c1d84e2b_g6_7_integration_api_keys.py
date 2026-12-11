"""g6_7_integration_api_keys

Revision ID: a3f9c1d84e2b
Revises: ec58d68c6c9f
Create Date: 2026-08-25 13:30:00

Подэтап G6.7, раздел 4: API-ключи как альтернатива Auth0/OAuth для
ChatGPT (MCP_V2_AUTH_MODE=api_key), после того как реальная DCR/PKCE/
harpoon-discovery цепочка для НОВОГО ChatGPT-коннектора оказалась
заблокирована инфраструктурой самого OpenAI (tunnel-service.gateway...
внутренний хост, недоступный ни нам, ни, судя по всему, стабильно самому
OpenAI на момент реализации этого режима. Полный ключ НИКОГДА не хранится —
только HMAC-хэш + короткий префикс для быстрого поиска записи.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'a3f9c1d84e2b'
down_revision: str | None = 'ec58d68c6c9f'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'integration_api_keys',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('key_prefix', sa.String(length=16), nullable=False),
        sa.Column('key_hash', sa.String(length=128), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('service_principal', sa.String(length=255), nullable=False),
        sa.Column('role', sa.String(length=32), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False, server_default='active'),
        sa.Column('allowed_domains', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('allowed_sources', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('allowed_tools', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('financial_access_level', sa.String(length=32), nullable=False, server_default='none'),
        sa.Column('document_access_level', sa.String(length=32), nullable=False, server_default='none'),
        sa.Column('allow_restricted', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('allow_highly_restricted', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('created_by', sa.String(length=255), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_used_ip_hash', sa.String(length=64), nullable=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('revoked_by', sa.String(length=255), nullable=True),
        sa.Column('rotation_parent_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['rotation_parent_id'], ['integration_api_keys.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key_prefix', name='uq_integration_api_keys_key_prefix'),
    )
    op.create_index(
        op.f('ix_integration_api_keys_key_prefix'), 'integration_api_keys', ['key_prefix'], unique=True
    )
    op.create_index(op.f('ix_integration_api_keys_status'), 'integration_api_keys', ['status'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_integration_api_keys_status'), table_name='integration_api_keys')
    op.drop_index(op.f('ix_integration_api_keys_key_prefix'), table_name='integration_api_keys')
    op.drop_table('integration_api_keys')

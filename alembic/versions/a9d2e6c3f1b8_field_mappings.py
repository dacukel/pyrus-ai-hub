"""add field_mappings table (Этап G3, раздел G3B-6)

Revision ID: a9d2e6c3f1b8
Revises: f7a3b6d2e8c1
Create Date: 2026-08-23 13:15:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'a9d2e6c3f1b8'
down_revision: str | None = 'f7a3b6d2e8c1'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'field_mappings',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('source_id', sa.Integer(), sa.ForeignKey('pyrus_sources.id', ondelete='CASCADE'), nullable=False),
        sa.Column('pyrus_field_id', sa.Integer(), nullable=False),
        sa.Column('pyrus_field_name', sa.String(length=255), nullable=False),
        sa.Column('pyrus_field_type', sa.String(length=64), nullable=False),
        sa.Column('canonical_field', sa.String(length=64), nullable=False),
        sa.Column('transformation', sa.Text(), nullable=True),
        sa.Column('validation_rule', sa.Text(), nullable=True),
        sa.Column('mapping_version', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('review_status', sa.String(length=32), nullable=False, server_default='auto_detected'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('source_id', 'pyrus_field_id', name='uq_field_mapping_source_field'),
    )
    op.create_index('ix_field_mappings_source_id', 'field_mappings', ['source_id'])
    op.create_index('ix_field_mappings_canonical_field', 'field_mappings', ['canonical_field'])


def downgrade() -> None:
    op.drop_index('ix_field_mappings_canonical_field', table_name='field_mappings')
    op.drop_index('ix_field_mappings_source_id', table_name='field_mappings')
    op.drop_table('field_mappings')

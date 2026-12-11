"""search documents (FTS) and web sessions

Revision ID: c3f1a9d2e6b4
Revises: 0a188233a57e
Create Date: 2026-08-22 12:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'c3f1a9d2e6b4'
down_revision: str | None = '0a188233a57e'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'task_search_documents',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('task_id', sa.Integer(), nullable=False),
        sa.Column('pyrus_task_id', sa.Integer(), nullable=False),
        sa.Column('primary_source_id', sa.Integer(), nullable=True),
        sa.Column('form_id', sa.Integer(), nullable=True),
        sa.Column('is_archived', sa.Boolean(), nullable=False),
        sa.Column('create_date', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_modified_date', sa.DateTime(timezone=True), nullable=True),
        sa.Column('current_step', sa.Integer(), nullable=True),
        sa.Column('title', sa.String(length=500), nullable=True),
        sa.Column('text_content', sa.Text(), nullable=False),
        sa.Column('has_analysis', sa.Boolean(), nullable=False),
        sa.Column('analysis_job_status', sa.String(length=32), nullable=True),
        sa.Column('analysis_is_stale', sa.Boolean(), nullable=False),
        sa.Column('request_type', sa.String(length=32), nullable=True),
        sa.Column('category', sa.String(length=255), nullable=True),
        sa.Column('priority', sa.String(length=32), nullable=True),
        sa.Column('status', sa.String(length=32), nullable=True),
        sa.Column('risk_flags', postgresql.ARRAY(sa.String(length=32)), nullable=False),
        sa.Column('data_sufficient', sa.Boolean(), nullable=True),
        sa.Column('confidence', sa.Float(), nullable=True),
        sa.Column('search_vector', postgresql.TSVECTOR(), nullable=True),
        sa.Column('indexed_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['task_id'], ['pyrus_tasks.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['primary_source_id'], ['pyrus_sources.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('task_id', name='uq_task_search_documents_task_id'),
    )
    op.create_index(
        op.f('ix_task_search_documents_pyrus_task_id'),
        'task_search_documents', ['pyrus_task_id'], unique=False,
    )
    op.create_index(
        op.f('ix_task_search_documents_primary_source_id'),
        'task_search_documents', ['primary_source_id'], unique=False,
    )
    op.create_index(
        op.f('ix_task_search_documents_form_id'),
        'task_search_documents', ['form_id'], unique=False,
    )
    op.create_index(
        op.f('ix_task_search_documents_last_modified_date'),
        'task_search_documents', ['last_modified_date'], unique=False,
    )
    op.create_index(
        op.f('ix_task_search_documents_request_type'),
        'task_search_documents', ['request_type'], unique=False,
    )
    op.create_index(
        op.f('ix_task_search_documents_priority'),
        'task_search_documents', ['priority'], unique=False,
    )
    op.create_index(
        op.f('ix_task_search_documents_status'),
        'task_search_documents', ['status'], unique=False,
    )
    op.execute(
        "CREATE INDEX ix_task_search_documents_search_vector "
        "ON task_search_documents USING GIN (search_vector)"
    )

    op.create_table(
        'user_sessions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('session_token_hash', sa.String(length=64), nullable=False),
        sa.Column('csrf_token', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ip_address', sa.String(length=64), nullable=True),
        sa.Column('user_agent', sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        op.f('ix_user_sessions_user_id'), 'user_sessions', ['user_id'], unique=False
    )
    op.create_index(
        op.f('ix_user_sessions_session_token_hash'),
        'user_sessions', ['session_token_hash'], unique=True,
    )


def downgrade() -> None:
    op.drop_index(op.f('ix_user_sessions_session_token_hash'), table_name='user_sessions')
    op.drop_index(op.f('ix_user_sessions_user_id'), table_name='user_sessions')
    op.drop_table('user_sessions')

    op.execute("DROP INDEX IF EXISTS ix_task_search_documents_search_vector")
    op.drop_index(op.f('ix_task_search_documents_status'), table_name='task_search_documents')
    op.drop_index(op.f('ix_task_search_documents_priority'), table_name='task_search_documents')
    op.drop_index(op.f('ix_task_search_documents_request_type'), table_name='task_search_documents')
    op.drop_index(op.f('ix_task_search_documents_last_modified_date'), table_name='task_search_documents')
    op.drop_index(op.f('ix_task_search_documents_form_id'), table_name='task_search_documents')
    op.drop_index(op.f('ix_task_search_documents_primary_source_id'), table_name='task_search_documents')
    op.drop_index(op.f('ix_task_search_documents_pyrus_task_id'), table_name='task_search_documents')
    op.drop_table('task_search_documents')

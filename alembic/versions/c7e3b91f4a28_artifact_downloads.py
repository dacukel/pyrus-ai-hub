"""GATE E.4C: artifact_downloads — подписанные временные ссылки на выгрузки

Написана вручную, а не autogenerate: в этом проекте autogenerate устойчиво
выдаёт ложные срабатывания (снос GIN-индексов document_fragments/
knowledge_articles/task_search_documents и uq_integration_api_keys_key_prefix).

Только СОЗДАЁТ новую таблицу — существующие данные не затрагиваются,
downgrade полностью обратим.

Revision ID: c7e3b91f4a28
Revises: 9a4c1f7b2e50
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c7e3b91f4a28"
down_revision = "9a4c1f7b2e50"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "artifact_downloads",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("artifact_id", sa.String(length=64), nullable=False),
        # Хранится ХЭШ токена: дамп таблицы не должен давать возможность
        # скачать файл.
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("owner_key_id", sa.Integer(), nullable=True),
        sa.Column("owner_identity", sa.String(length=255), nullable=False),
        sa.Column("purpose", sa.String(length=64), nullable=False),
        sa.Column("file_name", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=128), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("storage_name", sa.String(length=255), nullable=False),
        sa.Column("one_time", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("download_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("downloaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "details_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="{}",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("artifact_id", name="uq_artifact_downloads_artifact_id"),
        sa.UniqueConstraint("token_hash", name="uq_artifact_downloads_token_hash"),
    )
    op.create_index(
        "ix_artifact_downloads_owner_key_id", "artifact_downloads", ["owner_key_id"]
    )
    # Уборка просроченных идёт по expires_at — без индекса это seq scan на
    # каждой чистке.
    op.create_index("ix_artifact_downloads_expires_at", "artifact_downloads", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_artifact_downloads_expires_at", table_name="artifact_downloads")
    op.drop_index("ix_artifact_downloads_owner_key_id", table_name="artifact_downloads")
    op.drop_table("artifact_downloads")

"""GATE E.4C.2: статус, хэш и провенанс артефакта

Написана вручную, а не autogenerate (в проекте autogenerate устойчиво
выдаёт ложные срабатывания по GIN-индексам и uq_integration_api_keys_key_prefix).

Только ДОБАВЛЯЕТ колонки. Существующие строки получают безопасные
значения по умолчанию; downgrade полностью обратим.

Revision ID: d4b8c2f61a37
Revises: c7e3b91f4a28
"""

import sqlalchemy as sa
from alembic import op

revision = "d4b8c2f61a37"
down_revision = "c7e3b91f4a28"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Уже выданные артефакты помечаем READY: они создавались по старому
    # контракту, где статуса не было, а ссылка выдавалась сразу.
    op.add_column("artifact_downloads",
                  sa.Column("status", sa.String(length=16), nullable=False,
                            server_default="READY"))
    op.add_column("artifact_downloads",
                  sa.Column("storage_backend", sa.String(length=32), nullable=False,
                            server_default="shared_volume"))
    op.add_column("artifact_downloads", sa.Column("sha256", sa.String(length=64), nullable=True))
    op.add_column("artifact_downloads",
                  sa.Column("ready_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("artifact_downloads",
                  sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("artifact_downloads",
                  sa.Column("max_downloads", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("artifact_downloads", sa.Column("last_error", sa.String(length=255), nullable=True))
    op.add_column("artifact_downloads", sa.Column("reason_code", sa.String(length=64), nullable=True))
    op.add_column("artifact_downloads", sa.Column("query_hash", sa.String(length=32), nullable=True))
    op.add_column("artifact_downloads", sa.Column("task_ids_hash", sa.String(length=32), nullable=True))
    op.create_index("ix_artifact_downloads_status", "artifact_downloads", ["status"])


def downgrade() -> None:
    op.drop_index("ix_artifact_downloads_status", table_name="artifact_downloads")
    for column in ("task_ids_hash", "query_hash", "reason_code", "last_error",
                   "max_downloads", "deleted_at", "ready_at", "sha256",
                   "storage_backend", "status"):
        op.drop_column("artifact_downloads", column)

"""Автор задачи отдельными колонками

Автор задачи в Pyrus есть всегда, но в Hub он лежал только внутри
payload: у 14 187 задач — в normalized_payload, у остальных 47 572 —
внутри зашифрованного сырого payload (источники повышенной
чувствительности хранятся в redacted-режиме, и author из открытой части
вырезан).

Из-за этого событие «создал задачу» нельзя было отфильтровать запросом:
расшифровывать 47 тысяч payload на каждый вопрос о том, кто что делал за
неделю, — не вариант. Две колонки и индекс решают это раз и навсегда, а
сам payload остаётся нетронутым: колонки заполняются из него, а не вместо
него.

Revision ID: b7e2f91a4c05
Revises: f4a71b3d8e92
"""

import sqlalchemy as sa
from alembic import op

revision = "b7e2f91a4c05"
down_revision = "f4a71b3d8e92"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pyrus_tasks", sa.Column("author_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "pyrus_tasks", sa.Column("author_name", sa.String(length=255), nullable=True)
    )
    op.create_index("ix_pyrus_tasks_author_id", "pyrus_tasks", ["author_id"])

    # Дешёвая половина backfill: у задач с открытым payload автор уже лежит
    # рядом, отдельный проход с расшифровкой для них не нужен. Остальные
    # заполняет `python -m app.cli backfill-task-author`.
    op.execute(
        """
        UPDATE pyrus_tasks
        SET author_id = (normalized_payload->'author'->>'id')::bigint,
            author_name = btrim(
                coalesce(normalized_payload->'author'->>'last_name', '') || ' ' ||
                coalesce(normalized_payload->'author'->>'first_name', '')
            )
        WHERE normalized_payload ? 'author'
          AND normalized_payload->'author'->>'id' ~ '^[0-9]+$'
        """
    )


def downgrade() -> None:
    op.drop_index("ix_pyrus_tasks_author_id", table_name="pyrus_tasks")
    op.drop_column("pyrus_tasks", "author_name")
    op.drop_column("pyrus_tasks", "author_id")

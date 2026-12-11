"""Курсоры сквозных проходов

Инкрементальные обходчики берут «первые N» по свежести и потому имеют
постоянную слепую зону: задача, до которой очередь не дошла, не дойдёт
никогда, пока приходят более новые. Поэтому sweep должен обходить
«Заявка кассы.docx» лежало в задаче месяцами и в Hub не попало.

Курсор снимает это: проход идёт по возрастанию id, запоминает позицию и
после конца начинает круг заново. Каждая задача гарантированно получает
свою очередь за конечное время, независимо от потока новых.

Revision ID: d2f8a05c7e19
Revises: c9d31f6a2b48
"""

import sqlalchemy as sa
from alembic import op

revision = "d2f8a05c7e19"
down_revision = "c9d31f6a2b48"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sweep_cursors",
        sa.Column("name", sa.String(length=64), primary_key=True),
        sa.Column("position", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("cycles", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_batch_size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_result", sa.String(length=255), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("sweep_cursors")

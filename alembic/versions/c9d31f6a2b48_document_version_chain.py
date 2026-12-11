"""Цепочка версий вложения: root_file_id и pyrus_version

Pyrus отдаёт у файлового значения поля не только id/name/size/md5, но и
version, а у заменённого файла — root_id, указывающий на ПЕРВУЮ версию
цепочки. Hub эти два поля не сохранял вовсе, хотя dataclass дискавери
упоминал их в docstring.

Каждая версия — отдельная строка documents (ключ pyrus_file_id), поэтому
появление новой версии физически не может затереть предыдущую. Не хватало
только связи между ними и номера версии.

Revision ID: c9d31f6a2b48
Revises: b7e2f91a4c05
"""

import sqlalchemy as sa
from alembic import op

revision = "c9d31f6a2b48"
down_revision = "b7e2f91a4c05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents", sa.Column("root_file_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "documents", sa.Column("pyrus_version", sa.Integer(), nullable=True)
    )
    op.create_index("ix_documents_root_file_id", "documents", ["root_file_id"])
    # Заполнить из БД нечем: root_id и version никогда не сохранялись.
    # Значения восстанавливает повторное обнаружение по уже сохранённым
    # payload задач — `python -m app.cli rediscover-documents`, без единого
    # обращения к Pyrus API.


def downgrade() -> None:
    op.drop_index("ix_documents_root_file_id", table_name="documents")
    op.drop_column("documents", "pyrus_version")
    op.drop_column("documents", "root_file_id")

"""widen_field_mapping_name

Revision ID: e5a8c3f21d94
Revises: d84a2f0c9b17
Create Date: 2026-08-26 11:00:00

GATE C: живой крах detect-field-mappings --all-approved на источнике 19
("C|G Контрагенты" reclassified в approved_active этой сессией) —
pyrus_field_name VARCHAR(255) не вместил реальное название поля (376
символов, checkmark-поле с полным текстом согласия "Я ознакомлен(а) с
заключением Службы безопасности..."). Расширяет до TEXT (без лимита) —
названия полей не используются как ключи/индексы, лимит был
произвольным."""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'e5a8c3f21d94'
down_revision: str | None = 'd84a2f0c9b17'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column('field_mappings', 'pyrus_field_name', type_=sa.Text(), existing_type=sa.String(255))


def downgrade() -> None:
    op.execute("UPDATE field_mappings SET pyrus_field_name = left(pyrus_field_name, 255) WHERE length(pyrus_field_name) > 255")
    op.alter_column('field_mappings', 'pyrus_field_name', type_=sa.String(255), existing_type=sa.Text())

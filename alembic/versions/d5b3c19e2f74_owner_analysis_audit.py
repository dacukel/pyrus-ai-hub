"""GATE E.4D.1D §20: аудит прогона хранит вызванные инструменты и артефакты

Прогон записывал план — то есть намерение. Аудит обязан показывать
произошедшее: какие инструменты действительно вызывались и какие файлы были
выданы. Расхождение между планом и фактом — находка сама по себе, и увидеть
её можно только храня оба.

Revision ID: d5b3c19e2f74
Revises: c8f2e40a91d6
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d5b3c19e2f74"
down_revision = "c8f2e40a91d6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("owner_analysis_runs",
                  sa.Column("tools_called", postgresql.JSONB(), nullable=True))
    op.add_column("owner_analysis_runs",
                  sa.Column("artifacts", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("owner_analysis_runs", "artifacts")
    op.drop_column("owner_analysis_runs", "tools_called")

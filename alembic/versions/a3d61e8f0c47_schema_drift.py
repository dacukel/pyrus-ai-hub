"""GATE E.4D.1C.2: снимки шаблонов форм и события дрейфа

До сих пор изменение формы в Pyrus было видно только строкой в логе
`pyrus_source_structure_changed`, то есть практически невидимо: никто не
узнавал, что у формы появилось новое поле, пока владелец не замечал
пустую колонку в выгрузке.

Две таблицы, а не одна: снимок — это факт («шаблон был такой»), событие —
это работа («с этим надо что-то сделать»). Разбор события человеком не
должен переписывать историю снимков.

mapping_validated=false у события означает, что поле уже попадает в сырьё
и типизированный разбор, но ещё НЕ участвует в canonical-фактах и
метриках. Появление поля не может само сдвинуть ни одну сумму.

Revision ID: a3d61e8f0c47
Revises: f2a7c48d0b91
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a3d61e8f0c47"
down_revision = "f2a7c48d0b91"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "form_schema_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("form_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("form_name", sa.Text(), nullable=True),
        sa.Column("template_hash", sa.String(length=64), nullable=False),
        sa.Column("snapshot_version", sa.String(length=64), nullable=False),
        sa.Column("field_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("snapshot_json", postgresql.JSONB(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["source_id"], ["pyrus_sources.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("form_id", name="uq_form_schema_snapshot_form_id"),
    )

    op.create_table(
        "schema_drift_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("form_id", sa.String(length=32), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("drift_class", sa.String(length=32), nullable=False),
        sa.Column("field_id", sa.String(length=32), nullable=True),
        sa.Column("field_name", sa.Text(), nullable=True),
        sa.Column("before_json", postgresql.JSONB(), nullable=True),
        sa.Column("after_json", postgresql.JSONB(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("review_status", sa.String(length=32), nullable=False,
                  server_default="open"),
        sa.Column("mapping_validated", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["source_id"], ["pyrus_sources.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_schema_drift_events_form", "schema_drift_events",
                    ["form_id", "detected_at"])
    op.create_index("ix_schema_drift_events_status", "schema_drift_events",
                    ["review_status"])


def downgrade() -> None:
    op.drop_index("ix_schema_drift_events_status", table_name="schema_drift_events")
    op.drop_index("ix_schema_drift_events_form", table_name="schema_drift_events")
    op.drop_table("schema_drift_events")
    op.drop_table("form_schema_snapshots")

"""GATE E.1: payment_facts / payment_fact_components — одна задача = один платёж

Написана вручную, а не autogenerate. Причина: autogenerate в этом проекте
устойчиво выдаёт четыре ложных срабатывания (снос GIN-индексов
document_fragments/knowledge_articles/task_search_documents и
uq_integration_api_keys_key_prefix), и их всё равно пришлось бы вырезать.

Только СОЗДАЁТ новые таблицы. financial_facts не трогается: ни одна
существующая строка не изменяется и не удаляется — downgrade полностью
обратим, потому что новые таблицы производны от financial_facts и
пересобираются backfill-ом.

Revision ID: 9a4c1f7b2e50
Revises: 1d2c0d7e9b02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "9a4c1f7b2e50"
down_revision = "1d2c0d7e9b02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_facts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("payment_sequence", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("form_id", sa.Integer(), nullable=True),
        sa.Column("amount_total", sa.Numeric(18, 2), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=True),
        sa.Column("vat_rate", sa.String(length=32), nullable=True),
        sa.Column("vat_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("paid_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("outstanding_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("advance_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("refund_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("payment_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("planned_payment_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("due_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_order_number", sa.Text(), nullable=True),
        sa.Column("payment_order_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("counterparty_id", sa.Integer(), nullable=True),
        sa.Column("counterparty_name", sa.Text(), nullable=True),
        sa.Column("counterparty_inn", sa.String(length=32), nullable=True),
        sa.Column("counterparty_kpp", sa.String(length=32), nullable=True),
        sa.Column("payer_legal_entity_id", sa.Integer(), nullable=True),
        sa.Column("payer_legal_entity_name", sa.Text(), nullable=True),
        sa.Column("expense_category", sa.Text(), nullable=True),
        sa.Column("cost_center", sa.Text(), nullable=True),
        sa.Column("site_object", sa.Text(), nullable=True),
        sa.Column("payment_purpose", sa.Text(), nullable=True),
        sa.Column("contract_number", sa.Text(), nullable=True),
        sa.Column("payment_status", sa.String(length=32), nullable=True),
        sa.Column("current_step", sa.Integer(), nullable=True),
        sa.Column("current_approver", sa.Text(), nullable=True),
        sa.Column("amount_resolution_status", sa.String(length=32), nullable=False),
        sa.Column("amount_resolution_rule", sa.String(length=48), nullable=True),
        sa.Column("reason_code", sa.String(length=48), nullable=True),
        sa.Column("mapping_version", sa.String(length=32), nullable=False),
        sa.Column("validation_status", sa.String(length=32), nullable=False, server_default="valid"),
        sa.Column("reconciliation_status", sa.String(length=32), nullable=True),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=True),
        sa.Column("provenance", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["pyrus_tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_id"], ["pyrus_sources.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["counterparty_id"], ["counterparties.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["payer_legal_entity_id"], ["legal_entities.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", "payment_sequence", name="uq_payment_facts_task_sequence"),
    )
    op.create_index("ix_payment_facts_task_id", "payment_facts", ["task_id"])
    op.create_index("ix_payment_facts_source_id", "payment_facts", ["source_id"])
    op.create_index("ix_payment_facts_payment_date", "payment_facts", ["payment_date"])
    op.create_index("ix_payment_facts_status", "payment_facts", ["payment_status"])

    op.create_table(
        "payment_fact_components",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("payment_fact_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("financial_fact_id", sa.Integer(), nullable=True),
        sa.Column("source_reference", sa.String(length=64), nullable=True),
        sa.Column("pyrus_field_id", sa.String(length=64), nullable=True),
        sa.Column("field_name", sa.Text(), nullable=True),
        sa.Column("raw_value", sa.Text(), nullable=True),
        sa.Column("normalized_value", sa.Numeric(18, 2), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=True),
        sa.Column("semantic_role", sa.String(length=32), nullable=False),
        sa.Column("included_in_total", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("exclusion_reason", sa.String(length=64), nullable=True),
        sa.Column("mapping_method", sa.String(length=32), nullable=True),
        sa.Column("confidence", sa.Numeric(4, 3), nullable=True),
        sa.Column("provenance", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["payment_fact_id"], ["payment_facts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["pyrus_tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["financial_fact_id"], ["financial_facts.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_payment_fact_components_payment_fact_id", "payment_fact_components", ["payment_fact_id"]
    )
    op.create_index("ix_payment_fact_components_task_id", "payment_fact_components", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_payment_fact_components_task_id", table_name="payment_fact_components")
    op.drop_index(
        "ix_payment_fact_components_payment_fact_id", table_name="payment_fact_components"
    )
    op.drop_table("payment_fact_components")
    op.drop_index("ix_payment_facts_status", table_name="payment_facts")
    op.drop_index("ix_payment_facts_payment_date", table_name="payment_facts")
    op.drop_index("ix_payment_facts_source_id", table_name="payment_facts")
    op.drop_index("ix_payment_facts_task_id", table_name="payment_facts")
    op.drop_table("payment_facts")

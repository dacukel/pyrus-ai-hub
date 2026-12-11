"""GATE E.4D.1D: прогоны владельческой аналитики, манифесты и исправления

Владелец принимает решения по ответу. Через месяц у него есть право
спросить, откуда взялась цифра, и ответ «так посчиталось» не годится.
Прогон хранит вопрос, план, хэши запроса и набора задач, версии метрик и
сборки — тот же ответ воспроизводится по analysis_run_id.

Исправления живут отдельной таблицей: ошибочный вывод уже был сделан и уже
повлиял на решение. Стереть его — значит потерять причину, по которой
ошибка стала возможной.

Revision ID: c8f2e40a91d6
Revises: a3d61e8f0c47
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c8f2e40a91d6"
down_revision = "a3d61e8f0c47"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True),
                  server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "owner_analysis_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("analysis_run_id", sa.String(length=64), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("question_hash", sa.String(length=64), nullable=False),
        sa.Column("normalized_intent", sa.String(length=64), nullable=True),
        sa.Column("interpretation_json", postgresql.JSONB(), nullable=True),
        sa.Column("plan_json", postgresql.JSONB(), nullable=True),
        sa.Column("requested_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("effective_as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requested_period", postgresql.JSONB(), nullable=True),
        sa.Column("effective_period", postgresql.JSONB(), nullable=True),
        sa.Column("requested_scope", sa.String(length=64), nullable=True),
        sa.Column("effective_scope", sa.String(length=64), nullable=True),
        sa.Column("data_scope_version", sa.String(length=64), nullable=True),
        sa.Column("toolset_version", sa.String(length=64), nullable=True),
        sa.Column("tool_schema_hash", sa.String(length=64), nullable=True),
        sa.Column("build_commit", sa.String(length=64), nullable=True),
        sa.Column("metric_versions", postgresql.JSONB(), nullable=True),
        sa.Column("query_hash", sa.String(length=64), nullable=True),
        sa.Column("task_ids_hash", sa.String(length=64), nullable=True),
        sa.Column("source_ids", postgresql.JSONB(), nullable=True),
        sa.Column("form_ids", postgresql.JSONB(), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=True),
        sa.Column("api_key_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="ok"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("analysis_run_id", name="uq_owner_analysis_run_id"),
    )
    op.create_index("ix_owner_analysis_runs_created", "owner_analysis_runs", ["created_at"])
    op.create_index("ix_owner_analysis_runs_status", "owner_analysis_runs", ["status"])

    op.create_table(
        "query_evidence_manifests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("manifest_id", sa.String(length=64), nullable=False),
        sa.Column("analysis_run_id", sa.String(length=64), nullable=False),
        sa.Column("question", sa.Text(), nullable=True),
        sa.Column("interpreted_intent", sa.String(length=64), nullable=True),
        sa.Column("claim_risk_level", sa.String(length=16), nullable=True),
        sa.Column("manifest_json", postgresql.JSONB(), nullable=False),
        sa.Column("analysis_scope", sa.String(length=32), nullable=True),
        sa.Column("coverage_percent", sa.Float(), nullable=True),
        sa.Column("confidence", sa.String(length=16), nullable=True),
        sa.Column("query_hash", sa.String(length=64), nullable=True),
        sa.Column("task_ids_hash", sa.String(length=64), nullable=True),
        sa.Column("provenance_hash", sa.String(length=64), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("manifest_id", name="uq_query_evidence_manifest_id"),
    )
    op.create_index("ix_query_evidence_manifests_run", "query_evidence_manifests",
                    ["analysis_run_id"])

    op.create_table(
        "owner_analysis_claims",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("claim_id", sa.String(length=64), nullable=False),
        sa.Column("analysis_run_id", sa.String(length=64), nullable=False),
        sa.Column("claim_text", sa.Text(), nullable=False),
        sa.Column("claim_type", sa.String(length=64), nullable=True),
        sa.Column("claim_risk", sa.String(length=16), nullable=False, server_default="LOW"),
        sa.Column("claim_status", sa.String(length=48), nullable=False),
        sa.Column("metric_name", sa.String(length=128), nullable=True),
        sa.Column("metric_value", sa.Text(), nullable=True),
        sa.Column("metric_unit", sa.String(length=64), nullable=True),
        sa.Column("metric_version", sa.String(length=64), nullable=True),
        sa.Column("formula", sa.Text(), nullable=True),
        sa.Column("denominator", sa.Text(), nullable=True),
        sa.Column("confidence", sa.String(length=16), nullable=True),
        sa.Column("evidence_manifest_id", sa.String(length=64), nullable=True),
        sa.Column("limitations", sa.Text(), nullable=True),
        sa.Column("evidence_json", postgresql.JSONB(), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("claim_id", name="uq_owner_analysis_claim_id"),
    )
    op.create_index("ix_owner_analysis_claims_run", "owner_analysis_claims",
                    ["analysis_run_id"])
    op.create_index("ix_owner_analysis_claims_status", "owner_analysis_claims",
                    ["claim_status"])

    op.create_table(
        "owner_analysis_corrections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("correction_id", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("analysis_run_id", sa.String(length=64), nullable=True),
        sa.Column("question", sa.Text(), nullable=True),
        sa.Column("original_claim", sa.Text(), nullable=False),
        sa.Column("original_claim_class", sa.String(length=48), nullable=True),
        sa.Column("original_evidence_hash", sa.String(length=64), nullable=True),
        sa.Column("corrected_claim", sa.Text(), nullable=False),
        sa.Column("corrected_claim_class", sa.String(length=48), nullable=True),
        sa.Column("new_evidence", postgresql.JSONB(), nullable=True),
        sa.Column("affected_task_ids", postgresql.JSONB(), nullable=True),
        sa.Column("root_cause", sa.Text(), nullable=False),
        sa.Column("rule_version_before", sa.String(length=64), nullable=True),
        sa.Column("rule_version_after", sa.String(length=64), nullable=True),
        sa.Column("regression_test_id", sa.String(length=256), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="applied"),
        sa.Column("provenance", sa.Text(), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("correction_id", name="uq_owner_analysis_correction_id"),
    )
    op.create_index("ix_owner_analysis_corrections_status",
                    "owner_analysis_corrections", ["status"])


def downgrade() -> None:
    op.drop_index("ix_owner_analysis_corrections_status",
                  table_name="owner_analysis_corrections")
    op.drop_table("owner_analysis_corrections")
    op.drop_index("ix_owner_analysis_claims_status", table_name="owner_analysis_claims")
    op.drop_index("ix_owner_analysis_claims_run", table_name="owner_analysis_claims")
    op.drop_table("owner_analysis_claims")
    op.drop_index("ix_query_evidence_manifests_run", table_name="query_evidence_manifests")
    op.drop_table("query_evidence_manifests")
    op.drop_index("ix_owner_analysis_runs_status", table_name="owner_analysis_runs")
    op.drop_index("ix_owner_analysis_runs_created", table_name="owner_analysis_runs")
    op.drop_table("owner_analysis_runs")

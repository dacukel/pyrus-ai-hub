"""Sprint 1 §7–8: неизменяемый журнал изменений задачи и снимки

Владелец должен видеть не только текущее значение, но и прежнее. Прежнее
значение существует только в момент изменения: пересчитать его из текущего
состояния невозможно, и если его не записать, оно исчезает.

Pyrus отдаёт в комментарии имя изменённого поля и НОВОЕ значение; прежнего
не отдаёт вовсе. Поэтому old_value заполняется только из предыдущего
доказанного события того же поля, а флаг old_value_available отделяет «не
знаем» от «было пусто».

Revision ID: f4a71b3d8e92
Revises: d5b3c19e2f74
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f4a71b3d8e92"
down_revision = "d5b3c19e2f74"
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
        "task_audit_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("pyrus_task_id", sa.BigInteger(), nullable=False),
        sa.Column("event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor_id", sa.BigInteger(), nullable=True),
        sa.Column("actor_name", sa.String(length=255), nullable=True),
        sa.Column("actor_role", sa.String(length=128), nullable=True),
        sa.Column("event_type", sa.String(length=48), nullable=False),
        sa.Column("field_id", sa.String(length=64), nullable=True),
        sa.Column("field_name", sa.String(length=255), nullable=True),
        sa.Column("old_value", sa.Text(), nullable=True),
        sa.Column("new_value", sa.Text(), nullable=True),
        sa.Column("old_value_available", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("new_value_available", sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column("step_before", sa.Integer(), nullable=True),
        sa.Column("step_after", sa.Integer(), nullable=True),
        sa.Column("status_before", sa.String(length=64), nullable=True),
        sa.Column("status_after", sa.String(length=64), nullable=True),
        sa.Column("approval_before", sa.String(length=64), nullable=True),
        sa.Column("approval_after", sa.String(length=64), nullable=True),
        sa.Column("source_comment_id", sa.BigInteger(), nullable=True),
        sa.Column("source_event_type", sa.String(length=48), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("provenance", sa.Text(), nullable=True),
        sa.Column("confidence", sa.String(length=16), nullable=True),
        sa.Column("reason_code", sa.String(length=64), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("event_id", name="uq_task_audit_event_id"),
        sa.UniqueConstraint("task_id", "source_comment_id", "event_type",
                            "field_id", name="uq_task_audit_event"),
    )
    op.create_index("ix_task_audit_events_task", "task_audit_events",
                    ["task_id", "event_at"])
    op.create_index("ix_task_audit_events_type", "task_audit_events",
                    ["event_type", "event_at"])
    op.create_index("ix_task_audit_events_field", "task_audit_events",
                    ["task_id", "field_id", "event_at"])

    op.create_table(
        "task_field_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("snapshot_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("pyrus_task_id", sa.BigInteger(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_modified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("raw_hash", sa.String(length=64), nullable=True),
        sa.Column("typed_field_values", postgresql.JSONB(), nullable=True),
        sa.Column("attachments", postgresql.JSONB(), nullable=True),
        sa.Column("route_state", postgresql.JSONB(), nullable=True),
        sa.Column("payment_facts", postgresql.JSONB(), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("snapshot_id", name="uq_task_snapshot_id"),
        sa.UniqueConstraint("task_id", "raw_hash", name="uq_task_snapshot_hash"),
    )
    op.create_index("ix_task_field_snapshots_task", "task_field_snapshots",
                    ["task_id", "captured_at"])


def downgrade() -> None:
    op.drop_index("ix_task_field_snapshots_task", table_name="task_field_snapshots")
    op.drop_table("task_field_snapshots")
    op.drop_index("ix_task_audit_events_field", table_name="task_audit_events")
    op.drop_index("ix_task_audit_events_type", table_name="task_audit_events")
    op.drop_index("ix_task_audit_events_task", table_name="task_audit_events")
    op.drop_table("task_audit_events")

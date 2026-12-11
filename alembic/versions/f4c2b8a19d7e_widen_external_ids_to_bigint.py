"""Keep external/canonical identifiers within the Pyrus ID contract."""

import sqlalchemy as sa
from alembic import op

revision = "f4c2b8a19d7e"
down_revision = "d2f8a05c7e19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "provenance_links",
        "canonical_entity_id",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=False,
    )
    op.alter_column(
        "task_search_documents",
        "pyrus_task_id",
        existing_type=sa.Integer(),
        type_=sa.BigInteger(),
        existing_nullable=False,
    )


def downgrade() -> None:
    # PostgreSQL will reject this downgrade if an out-of-range value exists;
    # silent truncation would be worse than an explicit operator-visible stop.
    op.alter_column(
        "task_search_documents",
        "pyrus_task_id",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=False,
    )
    op.alter_column(
        "provenance_links",
        "canonical_entity_id",
        existing_type=sa.BigInteger(),
        type_=sa.Integer(),
        existing_nullable=False,
    )

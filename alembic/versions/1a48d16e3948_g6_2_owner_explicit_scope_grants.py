"""g6_2_owner_explicit_scope_grants

Revision ID: 1a48d16e3948
Revises: 44a795f8ead9
Create Date: 2026-08-24 15:19:30.267862

Раздел 12 мастер-промпта Этапа G6.2: 'даже owner получает только явно
утверждённые источники и документы'. Сидируем ОДИН явный (не implicit)
грант на роль owner: SourcePermission(pyrus_source_id=NULL, allowed=True)
и DomainPermission(business_domain_id=NULL, allowed=True) — широкий, но
РЕАЛЬНО СУЩЕСТВУЮЩИЙ ряд в БД (не "нет записи = разрешено всё"). Если
владелец захочет сузить доступ — удаляет этот ряд и добавляет конкретные
source_id/domain_id (см. app/services/auth/query_scope.py).
"""
import datetime
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '1a48d16e3948'
down_revision: str | None = '44a795f8ead9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    owner_role_id = conn.execute(sa.text("SELECT id FROM auth_roles WHERE name = 'owner'")).scalar()
    if owner_role_id is None:
        return  # раздел G6.1 миграция не применена — не должно случиться, но не падаем молча в даунстриме

    now = datetime.datetime.now(datetime.UTC)
    source_permissions = sa.table(
        'source_permissions',
        sa.column('role_id', sa.Integer),
        sa.column('pyrus_source_id', sa.Integer),
        sa.column('allowed', sa.Boolean),
        sa.column('created_at', sa.DateTime),
        sa.column('updated_at', sa.DateTime),
    )
    domain_permissions = sa.table(
        'domain_permissions',
        sa.column('role_id', sa.Integer),
        sa.column('business_domain_id', sa.Integer),
        sa.column('allowed', sa.Boolean),
        sa.column('created_at', sa.DateTime),
        sa.column('updated_at', sa.DateTime),
    )
    op.bulk_insert(
        source_permissions,
        [{
            'role_id': owner_role_id, 'pyrus_source_id': None, 'allowed': True,
            'created_at': now, 'updated_at': now,
        }],
    )
    op.bulk_insert(
        domain_permissions,
        [{
            'role_id': owner_role_id, 'business_domain_id': None, 'allowed': True,
            'created_at': now, 'updated_at': now,
        }],
    )


def downgrade() -> None:
    conn = op.get_bind()
    owner_role_id = conn.execute(sa.text("SELECT id FROM auth_roles WHERE name = 'owner'")).scalar()
    if owner_role_id is None:
        return
    conn.execute(
        sa.text(
            "DELETE FROM source_permissions WHERE role_id = :rid AND pyrus_source_id IS NULL"
        ),
        {"rid": owner_role_id},
    )
    conn.execute(
        sa.text(
            "DELETE FROM domain_permissions WHERE role_id = :rid AND business_domain_id IS NULL"
        ),
        {"rid": owner_role_id},
    )

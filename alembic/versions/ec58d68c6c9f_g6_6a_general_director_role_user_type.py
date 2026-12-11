"""g6_6a_general_director_role_user_type

Revision ID: ec58d68c6c9f
Revises: fd8df6a6236b
Create Date: 2026-08-25 00:30:00

Подэтап G6.6A, раздел 5/15: роль 'general_director' отсутствовала (только
owner/owners_office были active_for_assignment) — сидируется тем же
паттерном, что owners_office (fd8df6a6236b): active_for_assignment, но
реальный гейт по-прежнему authorized_user_invites, не сам статус роли.

Раздел 3/15: 'внутренний' и 'внешний' пользователь — одна и та же таблица
authorized_user_invites (уже проверенный, тестами покрытый путь
identity→role→scope), различие только в UX (expiry обязателен для
external, опционален для internal) и в отчётности. Добавлена колонка
user_type + expires_at сделан nullable (раньше NOT NULL — не позволяло
'без срока' для внутренних пользователей)."""
import datetime
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'ec58d68c6c9f'
down_revision: str | None = 'fd8df6a6236b'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'authorized_user_invites',
        sa.Column('user_type', sa.String(length=16), nullable=False, server_default='external'),
    )
    op.alter_column('authorized_user_invites', 'expires_at', existing_type=sa.DateTime(timezone=True), nullable=True)

    now = datetime.datetime.now(datetime.UTC)
    auth_roles = sa.table(
        'auth_roles',
        sa.column('name', sa.String),
        sa.column('status', sa.String),
        sa.column('description', sa.Text),
        sa.column('created_at', sa.DateTime),
        sa.column('updated_at', sa.DateTime),
    )
    op.bulk_insert(
        auth_roles,
        [{
            'name': 'general_director', 'status': 'active_for_assignment',
            'description': (
                'Внутренний пользователь верхнего уровня (не owner). Реальный гейт — '
                'authorized_user_invites (тот же механизм, что owners_office), '
                'default-deny + явные allowed_domains/sources/tools, заданные при создании доступа.'
            ),
            'created_at': now, 'updated_at': now,
        }],
    )


def downgrade() -> None:
    op.execute("DELETE FROM auth_roles WHERE name = 'general_director'")
    op.alter_column('authorized_user_invites', 'expires_at', existing_type=sa.DateTime(timezone=True), nullable=False)
    op.drop_column('authorized_user_invites', 'user_type')

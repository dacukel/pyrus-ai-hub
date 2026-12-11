"""Этап G6.3, раздел 7: безопасное управление authorized_user_invites —
без прямого SQL со стороны владельца (CLI/Web UI используют только эти
функции). Нельзя создать invite с role='owner' — жёсткая проверка здесь,
до записи в БД, а не только в identity.py на этапе первого входа (defense
in depth: даже ошибочный вызов сервиса не создаст такую запись)."""

import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.auth_v2 import ROLE_STATUS_ACTIVE, AuthorizedUserInvite, Role


class InviteError(Exception):
    pass


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def create_invite(
    db: Session,
    *,
    email: str,
    provider: str,
    role: str,
    user_type: str = "external",
    allowed_domains: list[str] | None = None,
    allowed_sources: list[int] | None = None,
    allowed_tools: list[str] | None = None,
    document_access_level: str = "none",
    financial_access_level: str = "none",
    expires_at: datetime.datetime | None,
    created_by: str,
) -> AuthorizedUserInvite:
    """Раздел 7: 'нельзя создать invite с role=owner', 'точный email',
    'verified provider' (проверяется на этапе первого входа, не здесь —
    сервер сам не может подтвердить provider заранее), 'default deny'
    (пустые allowed_* — валидное значение, означает deny all, не ошибка),
    'audit' (created_by обязателен). Этап G6.6A, раздел 12: `expires_at`
    обязателен для user_type='external', опционален (None = "без срока")
    только для 'internal' — тот же принцип define явно, не implicit."""
    if role == "owner":
        raise InviteError("Нельзя создать invite с role=owner (раздел 'РОЛЬ ВНЕШНЕГО ПОЛЬЗОВАТЕЛЯ')")
    if user_type not in ("internal", "external"):
        raise InviteError(f"user_type должен быть 'internal' или 'external', получено: {user_type!r}")
    email = email.strip().lower()
    if not email or "@" not in email:
        raise InviteError(f"некорректный email: {email!r}")
    if not created_by:
        raise InviteError("created_by обязателен (audit)")
    if user_type == "external" and expires_at is None:
        raise InviteError("expires_at обязателен для внешнего пользователя (user_type='external')")
    if expires_at is not None and expires_at <= _now():
        raise InviteError("expires_at должен быть в будущем")

    role_row = db.execute(select(Role).where(Role.name == role)).scalar_one_or_none()
    if role_row is None:
        raise InviteError(f"неизвестная роль: {role!r}")
    if role_row.status != ROLE_STATUS_ACTIVE:
        raise InviteError(f"роль {role!r} не active_for_assignment (status={role_row.status})")

    invite = AuthorizedUserInvite(
        expected_email=email,
        expected_provider=provider,
        assigned_role=role,
        user_type=user_type,
        allowed_domains=allowed_domains or [],
        allowed_sources=allowed_sources or [],
        allowed_tools=allowed_tools or [],
        document_access_level=document_access_level,
        financial_access_level=financial_access_level,
        status="pending",
        expires_at=expires_at,
        created_by=created_by,
    )
    db.add(invite)
    db.flush()
    return invite


def list_invites(db: Session, *, status: str | None = None) -> list[AuthorizedUserInvite]:
    stmt = select(AuthorizedUserInvite).order_by(AuthorizedUserInvite.id.desc())
    if status:
        stmt = stmt.where(AuthorizedUserInvite.status == status)
    return list(db.execute(stmt).scalars().all())


def get_invite(db: Session, invite_id: int) -> AuthorizedUserInvite | None:
    return db.get(AuthorizedUserInvite, invite_id)


def revoke_invite(db: Session, invite_id: int, *, revoked_by: str) -> AuthorizedUserInvite:
    if not revoked_by:
        raise InviteError("revoked_by обязателен (audit)")
    invite = db.get(AuthorizedUserInvite, invite_id)
    if invite is None:
        raise InviteError(f"invite {invite_id} не найден")
    if invite.status == "revoked":
        raise InviteError(f"invite {invite_id} уже revoked")
    invite.status = "revoked"
    invite.revoked_at = _now()
    db.flush()
    return invite


def expire_stale_invites(db: Session) -> int:
    """Раздел 7 (Этап G6.2) + Этап G6.6A раздел 12: зачистка ПО СТАТУСУ —
    и pending-приглашений с истёкшим expires_at (никогда не были приняты),
    И уже принятых ('active') с истёкшим expires_at (реальная деактивация
    доступа). ИСПРАВЛЕНО на G6.6A: раньше active-приглашения expiry не
    касался вообще ('роль остаётся до явного revoke') — это был реальный
    security-пробел (expires_at декоративен после accept); real-time-гейт
    уже есть в query_scope.py::_accepted_invite_for_identity (проверяется
    на каждом запросе независимо от статуса в БД), эта функция — вторичная
    гигиена статуса для отчётности/UI, не единственная линия защиты.
    NULL expires_at ('без срока') никогда не считается stale."""
    now = _now()
    stale = db.execute(
        select(AuthorizedUserInvite).where(
            AuthorizedUserInvite.status.in_(("pending", "active")),
            AuthorizedUserInvite.expires_at.is_not(None),
            AuthorizedUserInvite.expires_at <= now,
        )
    ).scalars().all()
    for invite in stale:
        invite.status = "expired"
    db.flush()
    return len(stale)

"""Этап G6.1, раздел 3/6/7: identity/role resolution, провайдер-агностично.

Уникальный идентификатор личности — (issuer, subject), НЕ email. Owner
назначается ТОЛЬКО по явному email из OIDC_OWNER_EMAILS (раздел 3: "не по
домену, не через X-Role, не через query parameter, не через MCP tool
input, не через текст запроса ChatGPT") — сравнение регистронезависимое,
но точное совпадение адреса, не домена."""

import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models.auth_v2 import (
    ROLE_STATUS_ACTIVE,
    AccessDecision,
    AuthorizedUserInvite,
    ExternalIdentity,
    Role,
    UserRoleAssignment,
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def owner_allowlist_emails(settings: Settings | None = None) -> set[str]:
    settings = settings or get_settings()
    raw = settings.oidc_owner_emails or ""
    return {email.strip().lower() for email in raw.split(",") if email.strip()}


def is_owner_email(email: str, settings: Settings | None = None) -> bool:
    return email.strip().lower() in owner_allowlist_emails(settings)


def allowed_hosted_domains(settings: Settings | None = None) -> set[str]:
    settings = settings or get_settings()
    raw = settings.oidc_allowed_domains or ""
    return {d.strip().lower() for d in raw.split(",") if d.strip()}


def is_allowed_domain(hosted_domain: str | None, settings: Settings | None = None) -> bool:
    """Раздел 9 Этапа G6.2: доп. защита через hosted domain — ВТОРИЧНАЯ,
    точный email allowlist остаётся обязательным условием отдельно.
    Пустой OIDC_ALLOWED_DOMAINS означает 'проверка не применяется' (не
    'всё разрешено' — точный email всё равно обязателен)."""
    allowed = allowed_hosted_domains(settings)
    if not allowed:
        return True
    if not hosted_domain:
        return False
    return hosted_domain.strip().lower() in allowed


def get_external_identity(db: Session, *, issuer: str, subject: str) -> ExternalIdentity | None:
    return db.execute(
        select(ExternalIdentity).where(ExternalIdentity.issuer == issuer, ExternalIdentity.subject == subject)
    ).scalar_one_or_none()


def get_or_create_external_identity(
    db: Session,
    *,
    provider: str,
    issuer: str,
    subject: str,
    email: str,
    email_verified: bool,
    hosted_domain: str | None = None,
    display_name: str | None = None,
    settings: Settings | None = None,
) -> ExternalIdentity:
    """Раздел 6: уникальность issuer+subject. Раздел 8: owner-роль
    назначается автоматически ТОЛЬКО при первом входе, ТОЛЬКО если email
    подтверждён провайдером и входит в OIDC_OWNER_EMAILS — иначе identity
    создаётся БЕЗ роли (default deny, раздел 7)."""
    now = _now()
    identity = get_external_identity(db, issuer=issuer, subject=subject)
    if identity is not None:
        identity.email = email
        identity.email_verified = email_verified
        identity.hosted_domain = hosted_domain
        identity.display_name = display_name
        identity.last_login_at = now
        db.flush()
        return identity

    identity = ExternalIdentity(
        provider=provider,
        issuer=issuer,
        subject=subject,
        email=email,
        email_verified=email_verified,
        hosted_domain=hosted_domain,
        display_name=display_name,
        status="active",
        first_login_at=now,
        last_login_at=now,
    )
    db.add(identity)
    db.flush()

    if email_verified and is_owner_email(email, settings) and is_allowed_domain(hosted_domain, settings):
        _assign_role(db, identity, "owner", assigned_by="system:oidc_owner_emails_bootstrap")
    elif email_verified:
        _assign_role_from_invite(db, identity, email=email, provider=provider)

    return identity


def _assign_role_from_invite(db: Session, identity: ExternalIdentity, *, email: str, provider: str) -> None:
    """G6.2, 'МОДЕЛЬ ПРИГЛАШЁННЫХ ПОЛЬЗОВАТЕЛЕЙ': первый вход внешнего
    пользователя разрешён только если email verified (проверено вызывающим
    кодом — см. elif выше) + email точно совпадает с активным приглашением
    + provider разрешён + приглашение не истекло + статус pending. НИКОГДА
    не назначает 'owner' (раздел 'РОЛЬ ВНЕШНЕГО ПОЛЬЗОВАТЕЛЯ') — только
    invite.assigned_role, и только если эта роль вообще определена и НЕ
    disabled_for_assignment."""
    invite = db.execute(
        select(AuthorizedUserInvite).where(
            AuthorizedUserInvite.expected_email == email.strip().lower(),
            AuthorizedUserInvite.status == "pending",
        )
    ).scalar_one_or_none()
    if invite is None:
        return
    if invite.assigned_role == "owner":
        return  # раздел явно запрещает автоматическое назначение owner внешнему пользователю
    if invite.expected_provider != provider:
        return
    if invite.expires_at is not None and invite.expires_at <= _now():
        invite.status = "expired"
        db.flush()
        return

    role = db.execute(select(Role).where(Role.name == invite.assigned_role)).scalar_one_or_none()
    if role is None or role.status != ROLE_STATUS_ACTIVE:
        return

    _assign_role(db, identity, invite.assigned_role, assigned_by=f"invite:{invite.id}")
    invite.status = "active"
    invite.accepted_identity_id = identity.id
    invite.accepted_at = _now()
    db.flush()


def get_active_roles_for_identity(db: Session, identity: ExternalIdentity) -> list[str]:
    """Раздел 8/14: disabled identity — 0 ролей независимо от назначений
    в user_role_assignments (аккаунт заблокирован целиком, не роль)."""
    if identity.status == "disabled" or identity.disabled_at is not None:
        return []
    return get_active_roles(db, identity.id)


def _assign_role(db: Session, identity: ExternalIdentity, role_name: str, *, assigned_by: str | None) -> None:
    role = db.execute(select(Role).where(Role.name == role_name)).scalar_one_or_none()
    if role is None or role.status != ROLE_STATUS_ACTIVE:
        return  # раздел 6: роль объявлена, но не активна для назначения — не назначаем
    existing = db.execute(
        select(UserRoleAssignment).where(
            UserRoleAssignment.external_identity_id == identity.id,
            UserRoleAssignment.role_id == role.id,
            UserRoleAssignment.revoked_at.is_(None),
        )
    ).scalar_one_or_none()
    if existing is not None:
        return
    db.add(
        UserRoleAssignment(
            external_identity_id=identity.id,
            role_id=role.id,
            assigned_by=assigned_by,
            assigned_at=_now(),
        )
    )
    db.flush()


def get_active_roles(db: Session, external_identity_id: int) -> list[str]:
    rows = db.execute(
        select(Role.name)
        .join(UserRoleAssignment, UserRoleAssignment.role_id == Role.id)
        .where(
            UserRoleAssignment.external_identity_id == external_identity_id,
            UserRoleAssignment.revoked_at.is_(None),
        )
    ).scalars().all()
    return list(rows)


def record_access_decision(
    db: Session,
    *,
    external_identity_id: int | None,
    role: str | None,
    capability: str,
    decision: str,
    resource_type: str | None = None,
    resource_id: str | None = None,
    reason: str | None = None,
) -> None:
    db.add(
        AccessDecision(
            external_identity_id=external_identity_id,
            role=role,
            capability=capability,
            resource_type=resource_type,
            resource_id=resource_id,
            decision=decision,
            reason=reason,
            decided_at=_now(),
        )
    )
    db.flush()

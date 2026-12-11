"""Этап G6.1: identity/roles/permissions для owner-only authenticated
API v2/MCP v2. Провайдер-агностично — не зависит от того, какой
Authorization Server выбран (см. docs/G6_AUTH_ARCHITECTURE_OPTIONS.md).
Уникальный идентификатор личности — (issuer, subject), НЕ email (раздел 6
мастер-промпта: "email не использовать как единственный неизменяемый
ID")."""

import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

# Раздел 6: полный набор ролей объявлен, но в G6.1 реально назначаема
# только "owner" — остальные "not_yet_approved" (см. Role.status ниже).
# G6.2 расширение: "owners_office" — ограниченная роль для приглашённых
# внешних пользователей (НЕ owner, назначается ТОЛЬКО через
# authorized_user_invites, никогда автоматически по email/домену).
ALL_ROLE_NAMES = (
    "owner", "accounting", "finance", "legal", "hr", "it",
    "technical", "auditor", "manager", "viewer", "owners_office",
)
ROLE_STATUS_ACTIVE = "active_for_assignment"
ROLE_STATUS_NOT_YET_APPROVED = "not_yet_approved"
ROLE_STATUS_DISABLED = "disabled_for_assignment"


class ExternalIdentity(Base, TimestampMixin):
    """Раздел 6: external_identities. Уникальность — issuer+subject."""

    __tablename__ = "external_identities"
    __table_args__ = (UniqueConstraint("issuer", "subject", name="uq_external_identity_issuer_subject"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    issuer: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    hosted_domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    first_login_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    disabled_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Role(Base, TimestampMixin):
    """Раздел 6: roles. Статичный справочник — все 10 ролей объявлены,
    но назначаемость (status) регулирует раздел 6/15."""

    __tablename__ = "auth_roles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default=ROLE_STATUS_NOT_YET_APPROVED, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class UserRoleAssignment(Base, TimestampMixin):
    """Раздел 6/7: реальная привязка identity -> role, назначаемая
    сервером (НЕ self-declared)."""

    __tablename__ = "user_role_assignments"
    __table_args__ = (
        UniqueConstraint("external_identity_id", "role_id", name="uq_user_role_assignment_identity_role"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    external_identity_id: Mapped[int] = mapped_column(
        ForeignKey("external_identities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role_id: Mapped[int] = mapped_column(ForeignKey("auth_roles.id", ondelete="CASCADE"), nullable=False)
    assigned_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DomainPermission(Base, TimestampMixin):
    """Раздел 6: domain_permissions. business_domain_id=NULL — правило
    применяется ко всем доменам."""

    __tablename__ = "domain_permissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("auth_roles.id", ondelete="CASCADE"), nullable=False, index=True)
    business_domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("business_domains.id", ondelete="CASCADE"), nullable=True
    )
    allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class SourcePermission(Base, TimestampMixin):
    """Раздел 6: source_permissions. pyrus_source_id=NULL — все источники."""

    __tablename__ = "source_permissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("auth_roles.id", ondelete="CASCADE"), nullable=False, index=True)
    pyrus_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("pyrus_sources.id", ondelete="CASCADE"), nullable=True
    )
    allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class FieldPermission(Base, TimestampMixin):
    """Раздел 6: field_permissions. canonical_field — имя канонического
    поля (напр. 'financial_amount', 'hr_salary'), не сырое Pyrus-поле."""

    __tablename__ = "field_permissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("auth_roles.id", ondelete="CASCADE"), nullable=False, index=True)
    canonical_field: Mapped[str] = mapped_column(String(128), nullable=False)
    allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class DocumentPermission(Base, TimestampMixin):
    """Раздел 8: 'для чувствительных документов — отдельное явное document
    permission'. Явный грант конкретной identity на конкретный документ."""

    __tablename__ = "document_permissions"
    __table_args__ = (
        UniqueConstraint("external_identity_id", "document_id", name="uq_document_permission_identity_document"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    external_identity_id: Mapped[int] = mapped_column(
        ForeignKey("external_identities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), nullable=False)
    granted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    granted_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthGrant(Base, TimestampMixin):
    """Раздел 6/10 (G6.1), решение раздела 10 (G6.2): Auth0 — Authorization
    Server, ChatGPT/MCP client — держатель access/refresh токенов по
    OAuth-контракту. Pyrus AI Hub — Resource Server, ему НЕ нужно хранить
    копию токена, чтобы валидировать его (валидация — через JWKS, без
    состояния, см. app/services/auth/auth0_validator.py). Поэтому эта
    таблица СОЗНАТЕЛЬНО НЕ заполняется автоматически при каждом запросе —
    только опциональный audit-механизм на будущее (например, если
    понадобится server-initiated revocation notification), НЕ дублирует
    хранилище токенов Auth0. Схема (шифрование AES-256-GCM,
    AUTH_TOKEN_ENCRYPTION_KEY) готова, если такая необходимость появится —
    но `app/integrations/mcp_v2/security_v2.py::resolve_role_for_validated_token`
    ничего сюда не пишет."""

    __tablename__ = "oauth_grants"

    id: Mapped[int] = mapped_column(primary_key=True)
    external_identity_id: Mapped[int] = mapped_column(
        ForeignKey("external_identities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    access_token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_version: Mapped[int] = mapped_column(Integer, nullable=False)
    token_type: Mapped[str] = mapped_column(String(32), default="Bearer", nullable=False)
    scope: Mapped[str] = mapped_column(String(512), nullable=False)
    resource: Mapped[str] = mapped_column(String(512), nullable=False)
    issued_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuthSession(Base, TimestampMixin):
    """Раздел 6: auth_sessions. Хранится ХЭШ токена сессии, не сырой
    токен (та же логика, что и app/web/sessions.py для web cookie)."""

    __tablename__ = "auth_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    external_identity_id: Mapped[int] = mapped_column(
        ForeignKey("external_identities.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    client_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_seen_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TokenRevocation(Base, TimestampMixin):
    """Раздел 6/10: token_revocations — ledger для logout/revocation и
    replay protection (jti/token_hash одноразово помечается отозванным)."""

    __tablename__ = "token_revocations"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    external_identity_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_identities.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)


class AccessDecision(Base, TimestampMixin):
    """Раздел 6/16: access_decisions — аудит allow/deny решений
    авторизации (в т.ч. для расследования prompt injection попыток)."""

    __tablename__ = "access_decisions"

    id: Mapped[int] = mapped_column(primary_key=True)
    external_identity_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_identities.id", ondelete="SET NULL"), nullable=True, index=True
    )
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    capability: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    extra: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)


INVITE_STATUSES = ("pending", "active", "expired", "revoked", "rejected")


class AuthorizedUserInvite(Base, TimestampMixin):
    """Этап G6.2, раздел 'МОДЕЛЬ ПРИГЛАШЁННЫХ ПОЛЬЗОВАТЕЛЕЙ': серверная
    предварительная авторизация внешнего пользователя (личный Google/
    ChatGPT аккаунт вне корпоративного workspace).
    Пользователь НЕ может изменить ни одно поле здесь — только владелец/
    администратор через прямой доступ к VM/БД (нет self-service API на
    этом этапе). Первый вход разрешён ТОЛЬКО если email verified + точное
    совпадение expected_email + provider разрешён + не истекло + identity
    не заблокирована + роль разрешена — см.
    app/services/auth/identity.py::_assign_role_from_invite."""

    __tablename__ = "authorized_user_invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    expected_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    expected_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    assigned_role: Mapped[str] = mapped_column(String(32), nullable=False)
    # Этап G6.6A, раздел 3: 'internal' | 'external' — тот же механизм
    # доступа (эта же таблица), различие только в UX/отчётности (expiry
    # обязателен для external, опционален для internal).
    user_type: Mapped[str] = mapped_column(String(16), default="external", nullable=False)
    # Списки имён/ID — интерпретируются в app/services/auth/query_scope.py.
    # Пусто ([]) означает "ничего не разрешено дополнительно" (default deny),
    # НЕ "всё разрешено".
    allowed_domains: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    allowed_sources: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    allowed_tools: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    document_access_level: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    financial_access_level: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    # Этап G6.6A, раздел 12: NULL = "без срока" (допустимо только для
    # user_type='internal' — проверяется в app/services/auth/invites.py, не
    # здесь). Было NOT NULL до этого этапа.
    expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    accepted_identity_id: Mapped[int | None] = mapped_column(
        ForeignKey("external_identities.id", ondelete="SET NULL"), nullable=True
    )
    accepted_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IntegrationApiKey(Base, TimestampMixin):
    """Этап G6.7, раздел 4: API-ключи как альтернативный (не единственный
    — см. Settings.mcp_v2_auth_mode) путь авторизации MCP v2, в обход
    Auth0/OAuth/DCR. Полный ключ НИКОГДА не хранится и не логируется —
    только key_hash (HMAC-SHA256 с server-side pepper) + key_prefix (для
    быстрого поиска без полного table scan). allowed_domains/sources/tools
    — тот же контракт, что AuthorizedUserInvite (пусто = default deny),
    плюс сентинел "ALL" (см. app/services/auth/api_keys.py) — явный,
    хранимый grant, не implicit code-level bypass (раздел 6: даже
    owner-ключ получает права через explicit preset)."""

    __tablename__ = "integration_api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False, unique=True, index=True)
    key_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    service_principal: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False, index=True)
    allowed_domains: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    allowed_sources: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    allowed_tools: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    financial_access_level: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    document_access_level: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    allow_restricted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    allow_highly_restricted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    rotation_parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("integration_api_keys.id", ondelete="SET NULL"), nullable=True
    )

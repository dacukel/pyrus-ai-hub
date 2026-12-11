"""Этап G6.3: единый AuthorizationContext + policy service — раздел 2/13
мастер-промпта: 'нельзя иметь разные правила в API v2 и MCP v2'. Оба
контура (app/integrations/mcp_v2/server.py и app/api/routes/v2_business.py)
вызывают ОДНИ И ТЕ ЖЕ функции отсюда.

AuthorizationContext строится ТОЛЬКО сервером, после проверки Auth0 access
token (role/identity_id приходят из app.integrations.mcp_v2.context —
ContextVar, устанавливаемый исключительно auth middleware). Ни одно поле
контекста не может быть получено из tool input/X-Role/query/body/текста
запроса/документа — раздел 2 явно запрещает это перечисляет каналы.

Раздел 4: пустой allowed_domains/allowed_sources/allowed_tools = DENY ALL,
не 'проверка не применяется'. Owner получает явные (не implicit) гранты
через реальные строки в source_permissions/domain_permissions (см.
app/services/auth/query_scope.py, миграция 1a48d16e3948) — представлены
здесь тем же ALL-сентинелом, что и раньше, НЕ implicit code-level bypass:
запись в БД существует и может быть отозвана."""

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

ALL: Literal["__ALL__"] = "__ALL__"  # сентинел: явный широкий грант (реальная строка в БД), не implicit bypass

Scope = frozenset[Any] | Literal["__ALL__"]

SAFE_DENIAL_MESSAGE = "У вашей учётной записи нет доступа к этому разделу данных."


@dataclass(frozen=True)
class AuthorizationContext:
    identity_id: int | None
    issuer: str | None
    subject: str | None
    verified_email: str | None
    role: str | None
    invite_id: int | None
    allowed_domains: Scope | None
    allowed_sources: Scope | None
    allowed_tools: Scope | None
    document_access_level: str  # "none" | "policy_only"
    financial_access_level: str  # "none" | "role_gated"
    # Этап G6.7, раздел 6/17: раньше sensitivity=restricted/highly_restricted
    # НЕ было отдельного гейта на уровне запроса — approved_active источник
    # был одинаково доступен независимо от sensitivity, если он входил в
    # allowed_sources (найдено при проектировании API-ключей: "Внутренние
    # платежи" — approved_active + enabled + HIGHLY_RESTRICTED — был бы
    # доступен без явного разрешения). Default False — deny by default,
    # owner explicit True (см. build_context ниже), не implicit bypass.
    allow_restricted: bool = False
    allow_highly_restricted: bool = False
    # GATE E.4C, разделы 9/13: какой именно ключ выполняет вызов. Нужно
    # для привязки артефакта к владельцу и для аудита tool-вызовов. Раньше
    # ID можно было получить только разбором строки subject ("api_key:66"),
    # что хрупко и неочевидно. Сам ключ здесь не хранится — только его ID
    # и префикс, который и так показывается как маска.
    api_key_id: int | None = None
    api_key_prefix: str | None = None
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)


ANONYMOUS_CONTEXT = AuthorizationContext(
    identity_id=None, issuer=None, subject=None, verified_email=None, role=None, invite_id=None,
    allowed_domains=None, allowed_sources=None, allowed_tools=None,
    document_access_level="none", financial_access_level="none",
)


class AccessDenied(Exception):
    """Раздел 5: safe denial — единое сообщение наружу, reason_code — только для audit."""

    def __init__(self, reason_code: str, message: str = SAFE_DENIAL_MESSAGE) -> None:
        self.reason_code = reason_code
        self.message = message
        super().__init__(message)


def build_context(db: Session, *, role: str | None, identity_id: int | None) -> AuthorizationContext:
    """Раздел 2: единственная точка построения контекста. role/identity_id
    приходят ИСКЛЮЧИТЕЛЬНО из уже провалидированного OAuth-контекста
    (app.integrations.mcp_v2.context) — эта функция сама Auth0 не проверяет,
    только резолвит scope из уже установленной identity."""
    if role is None or identity_id is None:
        return ANONYMOUS_CONTEXT

    from app.db.models.auth_v2 import AuthorizedUserInvite, ExternalIdentity

    identity = db.get(ExternalIdentity, identity_id)
    invite = db.execute(
        select(AuthorizedUserInvite).where(
            AuthorizedUserInvite.accepted_identity_id == identity_id,
            AuthorizedUserInvite.status == "active",
        )
    ).scalar_one_or_none()

    if invite is not None:
        allowed_domains: Scope = frozenset(invite.allowed_domains) if invite.allowed_domains else frozenset()
        allowed_sources: Scope = frozenset(invite.allowed_sources) if invite.allowed_sources else frozenset()
        allowed_tools: Scope = frozenset(invite.allowed_tools) if invite.allowed_tools else frozenset()
        document_access_level = invite.document_access_level
        financial_access_level = invite.financial_access_level
        invite_id: int | None = invite.id
        # AuthorizedUserInvite пока не имеет отдельных allow_restricted/
        # allow_highly_restricted полей (раздел 6/17 Этапа G6.7 добавил их
        # только для API-ключей) — приглашённые внешние пользователи не
        # получают эти уровни, пока явно не будет заведено (default deny).
        allow_restricted = False
        allow_highly_restricted = False
    elif role == "owner":
        # Раздел 4: не implicit bypass, а реальная широкая запись в
        # source_permissions/domain_permissions (см. query_scope.py,
        # миграция 1a48d16e3948). Явно ограничено role=='owner' —
        # остальные роли (кроме invite-based) пока НЕ активны для
        # назначения (только owner/owners_office active_for_assignment,
        # см. auth_roles), поэтому здесь намеренно НЕТ общего 'else' для
        # произвольной роли — если система когда-нибудь начнёт назначать
        # другие роли без explicit grants, они должны попасть в safe-deny
        # ветку ниже, а не унаследовать owner-подобный ALL по умолчанию.
        from app.services.auth.query_scope import get_allowed_domain_ids, get_allowed_source_ids

        domain_scope = get_allowed_domain_ids(db, role)
        source_scope = get_allowed_source_ids(db, role)
        allowed_domains = ALL if domain_scope == "ALL" else (frozenset(domain_scope) if domain_scope else frozenset())
        allowed_sources = ALL if source_scope == "ALL" else (frozenset(source_scope) if source_scope else frozenset())
        allowed_tools = ALL
        document_access_level = "policy_only"
        financial_access_level = "role_gated"
        invite_id = None
        # Раздел 6/17 Этапа G6.7: owner уже получает ALL domains/sources/
        # tools (явный grant выше, не bypass) — теперь то же самое явно и
        # для sensitivity restricted/highly_restricted, а не implicit
        # "sensitivity вообще не проверялась" (реальный пробел, найденный
        # при проектировании API-ключей).
        allow_restricted = True
        allow_highly_restricted = True
    else:
        # Раздел 4: default deny — роль без invite и без явного
        # owner-статуса не получает НИКАКОГО scope, пока для нее не
        # заведены собственные явные гранты (следующая волна ролей).
        allowed_domains = frozenset()
        allowed_sources = frozenset()
        allowed_tools = frozenset()
        document_access_level = "none"
        financial_access_level = "none"
        invite_id = None
        allow_restricted = False
        allow_highly_restricted = False

    return AuthorizationContext(
        identity_id=identity_id,
        issuer=identity.issuer if identity else None,
        subject=identity.subject if identity else None,
        verified_email=identity.email if identity else None,
        role=role,
        invite_id=invite_id,
        allowed_domains=allowed_domains,
        allowed_sources=allowed_sources,
        allowed_tools=allowed_tools,
        document_access_level=document_access_level,
        financial_access_level=financial_access_level,
        allow_restricted=allow_restricted,
        allow_highly_restricted=allow_highly_restricted,
    )


def _scope_allows(scope: Scope | None, value: object) -> bool:
    if scope is None:
        return False  # раздел 4: нет контекста вообще — deny all
    if scope == ALL:
        return True
    return value in scope


def check_tool_allowed(ctx: AuthorizationContext, tool_name: str) -> bool:
    return _scope_allows(ctx.allowed_tools, tool_name)


def check_domain_allowed(ctx: AuthorizationContext, domain: str | None) -> bool:
    if domain is None:
        return True  # инструмент без domain-параметра — фильтрация не применима на этом уровне
    return _scope_allows(ctx.allowed_domains, domain)


def check_source_allowed(ctx: AuthorizationContext, source_id: int | None) -> bool:
    if source_id is None:
        return True
    return _scope_allows(ctx.allowed_sources, source_id)


def check_sensitivity_allowed(ctx: AuthorizationContext, sensitivity: str) -> bool:
    """Этап G6.7, раздел 6/17: отдельный гейт для restricted/highly_
    restricted источников — независимо от того, входит ли source_id в
    allowed_sources. 'internal'/'public'/'confidential' не ограничены
    этой проверкой (только явно перечисленные два верхних уровня)."""
    if sensitivity == "highly_restricted":
        return ctx.allow_highly_restricted
    if sensitivity == "restricted":
        return ctx.allow_restricted
    return True


def check_financial_allowed(ctx: AuthorizationContext) -> bool:
    return ctx.financial_access_level != "none"


def check_document_allowed(ctx: AuthorizationContext) -> bool:
    return ctx.document_access_level != "none"


def record_decision(
    db: Session,
    ctx: AuthorizationContext,
    *,
    capability: str,
    decision: str,
    reason_code: str | None = None,
) -> None:
    """Раздел 14: audit — identity_id/role/tool/decision/reason_code, БЕЗ
    email в открытом виде/токенов/вопроса пользователя/PII."""
    from app.services.auth.identity import record_access_decision

    record_access_decision(
        db,
        external_identity_id=ctx.identity_id,
        role=ctx.role,
        capability=capability,
        decision=decision,
        reason=reason_code,
    )


def authorize_tool(
    db: Session,
    *,
    role: str | None,
    identity_id: int | None,
    tool_name: str,
    domain: str | None = None,
    source_id: int | None = None,
    requires_financial: bool = False,
    requires_document: bool = False,
) -> AuthorizationContext:
    """Раздел 3: единая точка входа — вызывается КАЖДЫМ из 20 MCP v2 tools
    ДО SQL-запроса за данными. Бросает AccessDenied с safe-сообщением
    (раздел 5) при отказе, пишет audit-запись (раздел 14) в обоих случаях.
    Строит контекст заново — для API v2 (раздел 1 Этапа G6.4), где
    контекст уже построен FastAPI-зависимостью, используйте
    authorize_with_context() ниже, чтобы не запрашивать БД дважды."""
    ctx = build_context(db, role=role, identity_id=identity_id)
    return authorize_with_context(
        db, ctx, tool_name=tool_name, domain=domain, source_id=source_id,
        requires_financial=requires_financial, requires_document=requires_document,
    )


def authorize_with_context(
    db: Session,
    ctx: AuthorizationContext,
    *,
    tool_name: str,
    domain: str | None = None,
    source_id: int | None = None,
    requires_financial: bool = False,
    requires_document: bool = False,
) -> AuthorizationContext:
    """Раздел 1/13 Этапа G6.4: та же проверка, что authorize_tool(), но
    для уже построенного AuthorizationContext (API v2 dependency) — единая
    логика между MCP v2 и API v2, БЕЗ повторного построения контекста."""
    if ctx.role is None:
        record_decision(db, ctx, capability=tool_name, decision="deny", reason_code="no_authorization_context")
        raise AccessDenied("no_authorization_context")

    if not check_tool_allowed(ctx, tool_name):
        record_decision(db, ctx, capability=tool_name, decision="deny", reason_code="tool_not_allowed")
        raise AccessDenied("tool_not_allowed")

    if not check_domain_allowed(ctx, domain):
        record_decision(db, ctx, capability=tool_name, decision="deny", reason_code="domain_not_allowed")
        raise AccessDenied("domain_not_allowed")

    if not check_source_allowed(ctx, source_id):
        record_decision(db, ctx, capability=tool_name, decision="deny", reason_code="source_not_allowed")
        raise AccessDenied("source_not_allowed")

    if requires_financial and not check_financial_allowed(ctx):
        record_decision(db, ctx, capability=tool_name, decision="deny", reason_code="financial_access_denied")
        raise AccessDenied("financial_access_denied")

    if requires_document and not check_document_allowed(ctx):
        record_decision(db, ctx, capability=tool_name, decision="deny", reason_code="document_access_denied")
        raise AccessDenied("document_access_denied")

    record_decision(db, ctx, capability=tool_name, decision="allow")
    return ctx

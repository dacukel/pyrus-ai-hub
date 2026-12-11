"""Этап G6.4, раздел 1: единая identity resolution для API v2 И MCP v2 —
'нельзя иметь отдельную/упрощённую production-логику API v2'. Оба контура
(app/api/routes/v2_business.py и app/integrations/mcp_v2/security_v2.py)
вызывают resolve_context_from_bearer_token() — ОДНУ функцию, не
дублирующую логику по-разному в каждом транспорте."""

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.services.auth.auth0_validator import (
    Auth0InsufficientScopeError,
    Auth0TokenError,
    validate_auth0_access_token,
)
from app.services.auth.policy import ANONYMOUS_CONTEXT, AuthorizationContext, build_context


def resolve_context_from_bearer_token(
    db: Session, token: str | None, *, settings: Settings | None = None
) -> AuthorizationContext:
    """Раздел 1: единственный путь получить AuthorizationContext из
    HTTP/MCP Bearer-токена. token=None/невалидный/auth_provider!=auth0 ->
    ANONYMOUS_CONTEXT (identity_id=None -> 401 у вызывающего слоя).
    Пробрасывает Auth0InsufficientScopeError — вызывающий обязан вернуть
    403, не 401 (раздел 11 Этапа G6.2)."""
    settings = settings or get_settings()
    if not token or settings.auth_provider != "auth0":
        return ANONYMOUS_CONTEXT

    try:
        validated = validate_auth0_access_token(token, settings=settings)
    except Auth0InsufficientScopeError:
        raise
    except Auth0TokenError:
        return ANONYMOUS_CONTEXT

    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    identity = get_or_create_external_identity(
        db,
        provider="auth0",
        issuer=validated.issuer,
        subject=validated.subject,
        email=validated.email or "",
        email_verified=validated.email_verified,
        hosted_domain=validated.hosted_domain,
        settings=settings,
    )
    db.commit()
    roles = get_active_roles_for_identity(db, identity)
    role = roles[0] if roles else None
    if role is None:
        return ANONYMOUS_CONTEXT
    return build_context(db, role=role, identity_id=identity.id)

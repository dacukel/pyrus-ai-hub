"""Этап G6.2, раздел 5/8: production-валидация Auth0 access token для
MCP v2. Используется официальная библиотека PyJWT (`jwt.PyJWKClient`) —
кэширует JWKS и автоматически обновляет набор ключей при неизвестном
`kid` (поддержка key rotation "из коробки", раздел 8).

ВАЖНО (проверенный факт, docs/SECURITY.md раздел 5):
access token с кастомным Auth0 API audience НЕ содержит
email/email_verified/hd по умолчанию — это claims ID-токена/userinfo, а
НЕ access token. Их нужно добавить Post-Login Action в Auth0 Dashboard
(`api.accessToken.setCustomClaim(namespace + "/claims/email", ...)`) —
см. docs/AUTH0_OWNER_SETUP_RU.md. Здесь claims читаются из
`{auth0_claim_namespace}/claims/{name}` — если Action не настроен,
email/email_verified/hosted_domain будут None/False, и владелец НЕ
получит роль owner (честный default-deny, не тихая поломка)."""

import time
from dataclasses import dataclass, field

import jwt
from jwt import PyJWKClient

from app.core.config import Settings, get_settings

_ALGORITHM = "RS256"
_JWK_CLIENT_CACHE: dict[str, PyJWKClient] = {}


class Auth0TokenError(Exception):
    """Токен отсутствует/невалиден — вызывающий код трактует это как 401.
    Не логировать сам Authorization header (раздел 10)."""


class Auth0InsufficientScopeError(Auth0TokenError):
    """Раздел 11 Этапа G6.2: токен подписан и валиден (issuer/audience/exp
    в порядке), но НЕ содержит обязательный scope — это 403, не 401."""


@dataclass(frozen=True)
class ValidatedAuth0Token:
    issuer: str
    subject: str
    audience: str
    email: str | None
    email_verified: bool
    hosted_domain: str | None
    scopes: frozenset[str] = field(default_factory=frozenset)
    expires_at: int = 0
    issued_at: int = 0


def _get_jwk_client(jwks_url: str) -> PyJWKClient:
    client = _JWK_CLIENT_CACHE.get(jwks_url)
    if client is None:
        client = PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=300)
        _JWK_CLIENT_CACHE[jwks_url] = client
    return client


def _required_config(settings: Settings) -> tuple[str, str, str]:
    """Возвращает (jwks_url, issuer, resource) или бросает Auth0TokenError."""
    if settings.auth_provider != "auth0":
        raise Auth0TokenError("auth_provider != 'auth0' — Auth0-валидация не настроена")
    resource = settings.auth0_audience or settings.auth0_resource_uri
    if not (settings.auth0_jwks_url and settings.auth0_issuer and resource):
        raise Auth0TokenError(
            "AUTH0_JWKS_URL/AUTH0_ISSUER/AUTH0_AUDIENCE(или AUTH0_RESOURCE_URI) не настроены"
        )
    return settings.auth0_jwks_url, settings.auth0_issuer, resource


def validate_auth0_access_token(token: str, *, settings: Settings | None = None) -> ValidatedAuth0Token:
    """Раздел 8: подпись(JWKS)/алгоритм/issuer/audience/exp/nbf/iat/scope —
    всё проверяет `jwt.decode` (issuer/audience/exp/nbf/iat встроены в
    PyJWT, `leeway` покрывает clock skew). Кастомные email/hd claims —
    читаются отдельно (см. docstring модуля)."""
    settings = settings or get_settings()
    jwks_url, issuer, resource = _required_config(settings)

    jwk_client = _get_jwk_client(jwks_url)
    try:
        signing_key = jwk_client.get_signing_key_from_jwt(token)
    except jwt.PyJWTError as exc:
        raise Auth0TokenError(f"не удалось получить signing key из JWKS: {exc}") from exc

    try:
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=[_ALGORITHM],
            issuer=issuer,
            audience=resource,
            leeway=settings.auth0_clock_skew_seconds,
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise Auth0TokenError(f"невалидный access token: {exc}") from exc

    subject = claims.get("sub")
    if not subject:
        raise Auth0TokenError("токен без sub claim")

    scope_str = claims.get("scope", "")
    scopes = frozenset(scope_str.split()) if scope_str else frozenset(claims.get("permissions", []))
    required = {s.strip() for s in (settings.auth0_required_scopes or "").split(",") if s.strip()}
    if required and not required.issubset(scopes):
        raise Auth0InsufficientScopeError(
            f"недостаточно scope: требуется {sorted(required)}, есть {sorted(scopes)}"
        )

    ns = settings.auth0_claim_namespace.rstrip("/")
    email = claims.get(f"{ns}/claims/email") if ns else None
    email_verified = bool(claims.get(f"{ns}/claims/email_verified", False)) if ns else False
    hosted_domain = claims.get(f"{ns}/claims/hd") if ns else None

    return ValidatedAuth0Token(
        issuer=claims["iss"],
        subject=subject,
        audience=resource,
        email=email,
        email_verified=email_verified,
        hosted_domain=hosted_domain,
        scopes=scopes,
        expires_at=int(claims.get("exp", 0)),
        issued_at=int(claims.get("iat", 0)),
    )


def token_is_fresh_enough(validated: ValidatedAuth0Token, *, now: int | None = None) -> bool:
    """Доп. sanity-check поверх встроенной exp-валидации PyJWT — на случай
    вызова validate_auth0_access_token с уже распарсенным (не свежим)
    объектом в тестах/кэше."""
    now = now if now is not None else int(time.time())
    return validated.expires_at > now

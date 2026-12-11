"""Этап G6.1/G6.2, раздел 11/12/13: аутентификация MCP v2.

Два независимых слоя (defense in depth), оба обязательны:

1. Сеть — сервис `mcp_v2` публикуется ТОЛЬКО на 127.0.0.1 хоста
   (docker-compose, аналогично MCP v1 на 8090).
2. Прикладной слой — Bearer-токен ОБЯЗАТЕЛЕН для ЛЮБОГО запроса (кроме
   /healthz, /readyz, /.well-known/oauth-protected-resource). Принимается
   ЛИБО статический `MCP_V2_INTERNAL_TOKEN` (defense-in-depth транспортный
   слой, ОТДЕЛЬНЫЙ secret от MCP_INTERNAL_TOKEN v1 — раздел 10), ЛИБО
   реальный Auth0 access token (`AUTH_PROVIDER=auth0`).

Роль (для role-gated инструментов) — ОТДЕЛЬНО от internal-token слоя:
устанавливается через app.integrations.mcp_v2.context.set_current_role()
ТОЛЬКО если Bearer — реально провалидированный Auth0 access token, ведущий
к идентичности с активной ролью в БД (app/services/auth/identity.py).
Статический MCP_V2_INTERNAL_TOKEN сам по себе НИКОГДА не выдаёт роль —
он открывает только транспорт (раздел 12: 'Tool input не содержит role',
роль не может быть подменена ни одним каналом, которым управляет
вызывающий)."""

import hashlib
import hmac

from sqlalchemy.orm import Session
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from app.core.config import Settings, get_settings
from app.integrations.mcp_v2.context import set_current_api_key_context, set_current_role
from app.services.auth.auth0_validator import (
    Auth0InsufficientScopeError,
    Auth0TokenError,
    ValidatedAuth0Token,
    validate_auth0_access_token,
)

_UNPROTECTED_PATHS = frozenset({"/healthz", "/readyz", "/.well-known/oauth-protected-resource"})

#: Путь, по которому FastMCP публикует streamable-http эндпоинт. Обязан
#: совпадать со `streamable_http_path` в server.py — совпадение проверяется
#: тестом, потому что рассинхронизация здесь ломает OAuth discovery молча
#: (метаданные начинают отдаваться не по тому пути, который спрашивает
#: клиент, и подключение нового приложения падает без внятной причины).
MCP_V2_HTTP_PATH = "/mcp"


def _resource_path_suffix(settings: Settings) -> str:
    """Раздел 12 (продолжение G6.4): RFC 9728 требует well-known metadata
    ПО ПУТИ РЕСУРСА, если у canonical resource URI есть непустой path
    (наш — https://.../mcp, путь "/mcp"), не только по origin-корню.
    tunnel-client (и, предположительно, ChatGPT через тот же контракт)
    запрашивает именно /.well-known/oauth-protected-resource{path} —
    без этого второго маршрута discovery через Tunnel v2 падает
    ('protected resource metadata missing resource'), хотя прямой
    curl по корневому пути работал (см. docs/ARCHITECTURE.md)."""
    from urllib.parse import urlsplit

    resource = settings.auth0_audience or settings.auth0_resource_uri or ""
    path = urlsplit(resource).path
    return path if path and path != "/" else ""


def _resource_path_suffixes(settings: Settings) -> set[str]:
    """ВСЕ пути, по которым клиент может спросить метаданные ресурса.

    Живой дефект (обнаружен при подключении второго приложения ChatGPT:
    «Не удалось добавить ссылку на коннектор»). Суффикс считался ТОЛЬКО
    из audience, а у него свой путь — /v1/mcp/tunnel_<id>. tunnel-client
    же выводит путь из MCP_SERVER_URL, то есть спрашивает
    /.well-known/oauth-protected-resource/mcp. Пути не совпадали:

        Hub открывал  .../oauth-protected-resource/v1/mcp/tunnel_6a8...
        клиент просил .../oauth-protected-resource/mcp          -> 401

    Первое приложение это не задевало: оно уже зарегистрировано и
    discovery заново не выполняет. Каждое НОВОЕ подключение падало.

    Отдаём метаданные по обоим путям. Раскрытия здесь нет: тот же
    документ уже публикуется по корневому пути и по RFC 9728 является
    публичным.
    """
    suffixes = {_resource_path_suffix(settings)}
    # Путь локального MCP-сервера — именно из него клиент выводит
    # well-known URL, подключаясь к серверу, а не к audience.
    suffixes.add(MCP_V2_HTTP_PATH)
    return {s for s in suffixes if s and s != "/"}


async def _healthz(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


async def _readyz(request: Request) -> JSONResponse:
    settings = get_settings()
    return JSONResponse(
        {
            "enable_mcp_v2": settings.enable_mcp_v2,
            "auth_provider": settings.auth_provider,
            "internal_token_configured": bool(
                settings.mcp_v2_internal_token and settings.mcp_v2_internal_token != "replace_me"
            ),
            "auth0_configured": bool(
                settings.auth_provider == "auth0"
                and settings.auth0_jwks_url
                and settings.auth0_issuer
                and (settings.auth0_audience or settings.auth0_resource_uri)
            ),
        }
    )


def _protected_resource_metadata(settings: Settings) -> dict:
    """Раздел 11: OAuth Protected Resource Metadata (RFC 9728)."""
    resource = settings.auth0_audience or settings.auth0_resource_uri or None
    authorization_servers = [settings.auth0_issuer] if settings.auth0_issuer else []
    scopes = [s.strip() for s in (settings.auth0_required_scopes or "").split(",") if s.strip()]
    return {
        "resource": resource,
        "authorization_servers": authorization_servers,
        "scopes_supported": scopes,
        "bearer_methods_supported": ["header"],
    }


async def _protected_resource_metadata_endpoint(request: Request) -> JSONResponse:
    return JSONResponse(_protected_resource_metadata(get_settings()))


def _www_authenticate_header(settings: Settings, *, error: str | None = None, scope: str | None = None) -> str:
    resource_metadata_uri = (
        f"{(settings.auth0_audience or settings.auth0_resource_uri or '').rstrip('/')}"
        "/.well-known/oauth-protected-resource"
    )
    parts = [f'resource_metadata="{resource_metadata_uri}"']
    if error:
        parts.append(f'error="{error}"')
    if scope:
        parts.append(f'scope="{scope}"')
    return "Bearer " + ", ".join(parts)


def resolve_role_for_validated_token(
    validated: ValidatedAuth0Token, settings: Settings, *, db: Session | None = None
) -> str | None:
    """Раздел 8/9: identity resolution + owner/invite assignment/lookup в
    БД. Побочный эффект: выставляет и identity_id в ContextVar
    (app.integrations.mcp_v2.context) — нужен для per-invite query-scope
    enforcement внешних пользователей (раздел 12/'МОДЕЛЬ ПРИГЛАШЁННЫХ
    ПОЛЬЗОВАТЕЛЕЙ'), возвращаемое значение (str | None) не меняется —
    обратная совместимость с существующим покрытием тестами.

    db=None (реальный production-путь через middleware) — открывает
    собственную короткоживущую SessionLocal() и коммитит. db=<переданная
    сессия> (тесты — SAVEPOINT-изолированная db_session фикстура) — НЕ
    открывает новую сессию и НЕ коммитит, работает в транзакции вызывающего
    — иначе тесты через эту функцию оставляли бы РЕАЛЬНЫЕ, не откатываемые
    строки в external_identities на каждый прогон regression (найдено при
    разработке — раздел 14 G6.2, см. docs/ARCHITECTURE.md)."""
    from app.services.auth.identity import (
        get_active_roles_for_identity,
        get_or_create_external_identity,
    )

    if db is not None:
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
        roles = get_active_roles_for_identity(db, identity)
        role = roles[0] if roles else None
        set_current_role(role, identity_id=identity.id if role else None)
        return role

    from app.db.session import SessionLocal

    owned_db = SessionLocal()
    try:
        identity = get_or_create_external_identity(
            owned_db,
            provider="auth0",
            issuer=validated.issuer,
            subject=validated.subject,
            email=validated.email or "",
            email_verified=validated.email_verified,
            hosted_domain=validated.hosted_domain,
            settings=settings,
        )
        owned_db.commit()
        roles = get_active_roles_for_identity(owned_db, identity)
        role = roles[0] if roles else None
        set_current_role(role, identity_id=identity.id if role else None)
        return role
    finally:
        owned_db.close()


def verify_api_key_bearer(
    token: str, request: Request | None, *, settings: Settings | None = None, db: Session | None = None
) -> bool:
    """Этап G6.7, раздел 3/7: MCP_V2_AUTH_MODE=api_key/hybrid — проверка
    integration_api_keys вместо/до Auth0. Побочный эффект (как и у
    verify_oauth_access_token): выставляет AuthorizationContext целиком
    через set_current_api_key_context() — раздел 7 требует, чтобы
    API-key-путь использовал тот же PolicyService/AuthorizationContext,
    не отдельный обход. Возвращает True при успехе (в отличие от
    OAuth-варианта, роль здесь не единственное, что нужно вызывающему).

    db=None (реальный production-путь через middleware) — открывает
    собственную короткоживущую SessionLocal() и коммитит. db=<переданная
    сессия> (тесты — SAVEPOINT-изолированная db_session фикстура) — та же
    причина, что resolve_role_for_validated_token выше (раздел 14 G6.2)."""
    settings = settings or get_settings()
    from app.services.auth.api_keys import (
        build_context_from_api_key,
        record_key_usage,
        verify_api_key,
    )

    if db is not None:
        row = verify_api_key(db, token, settings=settings)
        if row is None:
            return False
        set_current_api_key_context(build_context_from_api_key(row))
        return True

    from app.db.session import SessionLocal

    owned_db = SessionLocal()
    db = owned_db
    try:
        row = verify_api_key(db, token, settings=settings)
        if row is None:
            return False
        ctx = build_context_from_api_key(row)
        set_current_api_key_context(ctx)
        ip = request.client.host if request and request.client else None
        ip_hash = hashlib.sha256(ip.encode()).hexdigest() if ip else None
        record_key_usage(db, row, ip_hash=ip_hash)
        return True
    finally:
        db.close()


def verify_oauth_access_token(token: str, *, settings: Settings | None = None) -> str | None:
    """Раздел 5/8: реальная Auth0-валидация, если AUTH_PROVIDER=auth0 и
    настроен; иначе честный default-deny (None) — не притворяется рабочей
    интеграцией, которой ещё нет (раздел 23 мастер-промпта). Пробрасывает
    Auth0InsufficientScopeError — вызывающий middleware обязан вернуть 403,
    не 401 (раздел 11: 'при валидном токене без прав — HTTP 403')."""
    settings = settings or get_settings()
    if settings.auth_provider != "auth0":
        return None
    try:
        validated = validate_auth0_access_token(token, settings=settings)
    except Auth0InsufficientScopeError:
        raise
    except Auth0TokenError:
        return None
    return resolve_role_for_validated_token(validated, settings)


class McpV2AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        settings = get_settings()
        unprotected = _UNPROTECTED_PATHS | {
            f"/.well-known/oauth-protected-resource{suffix}"
            for suffix in _resource_path_suffixes(settings)
        }
        if request.url.path in unprotected:
            return await call_next(request)
        if not settings.enable_mcp_v2:
            return JSONResponse({"error": "mcp_v2 отключён (ENABLE_MCP_V2=false)"}, status_code=503)

        internal_token = settings.mcp_v2_internal_token
        if not internal_token or internal_token == "replace_me":
            return JSONResponse({"error": "MCP_V2_INTERNAL_TOKEN не настроен на сервере"}, status_code=500)

        authorization = request.headers.get("authorization", "")
        supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
        if not supplied:
            return JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": _www_authenticate_header(settings)},
            )

        set_current_role(None)
        if not hmac.compare_digest(supplied, internal_token):
            auth_mode = settings.mcp_v2_auth_mode
            authenticated = False

            # Раздел 3 Этапа G6.7: api_key — быстрая, независимая от Auth0
            # проверка; hybrid пробует её первой (дешевле — префикс-lookup,
            # не JWKS/сеть), затем падает на Auth0, если ключ не подошёл.
            if auth_mode in ("api_key", "hybrid"):
                authenticated = verify_api_key_bearer(supplied, request, settings=settings)

            if not authenticated and auth_mode in ("oauth", "hybrid"):
                try:
                    role = verify_oauth_access_token(supplied, settings=settings)
                except Auth0InsufficientScopeError:
                    return JSONResponse(
                        {"error": "insufficient_scope"},
                        status_code=403,
                        headers={
                            "WWW-Authenticate": _www_authenticate_header(
                                settings, error="insufficient_scope", scope=settings.auth0_required_scopes
                            )
                        },
                    )
                authenticated = role is not None
                # Роль (и identity_id) уже выставлены внутри resolve_role_
                # for_validated_token (вызывается из verify_oauth_access_
                # token) — повторный set_current_role(role) здесь стёр бы
                # identity_id обратно в None (раздел 12 G6.2).

            if not authenticated:
                return JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": _www_authenticate_header(settings, error="invalid_token")},
                )

        return await call_next(request)


class McpV2ToolAuditMiddleware:
    """GATE E.4C, разделы 1/13: одна запись аудита на каждый tools/call.

    ЧИСТЫЙ ASGI, а НЕ BaseHTTPMiddleware — и это не стилистика.

    Первая версия наследовала BaseHTTPMiddleware, вычитывала тело через
    `await request.body()` и подменяла `request._receive`, чтобы вернуть
    тело обратно в поток. Это сломало ВЕСЬ MCP-эндпоинт: обёртка
    BaseHTTPMiddleware ведёт собственный учёт ASGI-сообщений, и повторный
    `http.request` после закрытия потока роняет её изнутри —

        RuntimeError: Unexpected message received: http.request
        starlette/middleware/base.py:54 in wrapped_receive

    Снаружи это выглядело безобидно: заголовки уже ушли, поэтому клиент
    получал HTTP 200 с ПУСТЫМ телом. ChatGPT на этом переставал обновлять
    список действий — отвалились и новое приложение, и все ранее
    работавшие.

    Здесь поток не подменяется. Тело НАБЛЮДАЕТСЯ по мере того, как его
    читает нижележащее приложение: сообщения проходят как есть, копии
    чанков накапливаются рядом. Аудит пишется после ответа, когда тело
    уже собрано.
    """

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        import json
        import time

        from app.integrations.mcp_v2 import tool_audit
        from app.integrations.mcp_v2.context import (
            get_current_api_key_context,
            get_current_role,
        )

        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []

        async def observing_receive():  # type: ignore[no-untyped-def]
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body")
                if body:
                    chunks.append(body)
            return message

        response_status = {"code": 0}

        async def observing_send(message):  # type: ignore[no-untyped-def]
            if message.get("type") == "http.response.start":
                response_status["code"] = message.get("status", 0)
            await send(message)

        tool_audit.reset_tool_metrics()
        started = time.monotonic()
        failed = False
        try:
            await self.app(scope, observing_receive, observing_send)
        except Exception:
            failed = True
            raise
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            tool_name: str | None = None
            arguments: dict | None = None
            try:
                payload = json.loads(b"".join(chunks) or b"{}")
                if isinstance(payload, dict) and payload.get("method") == "tools/call":
                    params = payload.get("params") or {}
                    tool_name = params.get("name")
                    raw_args = params.get("arguments")
                    arguments = raw_args if isinstance(raw_args, dict) else None
            except (ValueError, TypeError):
                tool_name = None

            if tool_name:
                ctx = get_current_api_key_context()
                metrics = tool_audit.get_tool_metrics()
                metrics.pop("allowed", None)
                tool_audit.write_tool_call_audit(
                    tool_name=tool_name,
                    arguments=arguments,
                    key_id=ctx.api_key_id if ctx else None,
                    key_prefix=ctx.api_key_prefix if ctx else None,
                    role=get_current_role(),
                    status="exception" if failed else "ok",
                    duration_ms=duration_ms,
                    http_status=response_status["code"] or (500 if failed else 0),
                    metrics=metrics,
                )


def wrap_app_with_mcp_v2_auth(app: Starlette) -> Starlette:
    """См. app/integrations/mcp/security.py про причину модификации
    существующего Starlette-инстанса на месте (lifespan FastMCP)."""
    app.router.routes.insert(0, Route("/healthz", _healthz))
    app.router.routes.insert(0, Route("/readyz", _readyz))
    app.router.routes.insert(
        0, Route("/.well-known/oauth-protected-resource", _protected_resource_metadata_endpoint)
    )
    for suffix in sorted(_resource_path_suffixes(get_settings())):
        app.router.routes.insert(
            0,
            Route(
                f"/.well-known/oauth-protected-resource{suffix}",
                _protected_resource_metadata_endpoint,
            ),
        )
    # Порядок важен: аудит вставляется ПЕРВЫМ в список, поэтому в стеке
    # оказывается ПОД аутентификацией и видит уже установленный контекст
    # ключа. Обратный порядок писал бы key_id=None у каждой записи.
    app.user_middleware.insert(0, Middleware(McpV2ToolAuditMiddleware))
    app.user_middleware.insert(0, Middleware(McpV2AuthMiddleware))
    app.middleware_stack = app.build_middleware_stack()
    return app

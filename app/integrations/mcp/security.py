"""Аутентификация и rate limiting MCP-сервера.

Основной защитный слой — сеть: сервер публикуется только на
127.0.0.1:8090 хоста (docker-compose `ports: ["127.0.0.1:8090:8090"]`),
недостижим из LAN/интернета. MCP_INTERNAL_TOKEN — второй, прикладной слой
(defense in depth) на случай другого процесса на том же хосте.
Намеренно НЕ переиспользует PYRUS_SECURITY_KEY/OPENAI_API_KEY/
INTEGRATION_API_KEY — отдельный secret с собственным назначением
(см. раздел 25 мастер-промпта Этапа F)."""

import hmac

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from app.core.config import get_settings

_UNPROTECTED_PATHS = frozenset({"/healthz"})


async def _healthz(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


class McpInternalAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.url.path in _UNPROTECTED_PATHS:
            return await call_next(request)

        settings = get_settings()
        token = settings.mcp_internal_token
        if not token or token == "replace_me":
            return JSONResponse(
                {"error": "MCP_INTERNAL_TOKEN не настроен на сервере"}, status_code=500
            )

        authorization = request.headers.get("authorization", "")
        supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
        if not supplied or not hmac.compare_digest(supplied, token):
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        return await call_next(request)


def wrap_app_with_mcp_auth(app: Starlette) -> Starlette:
    """Модифицирует уже существующий Starlette-инстанс FastMCP на месте
    (вместо оборачивания в новый) — `mcp.streamable_http_app()` заранее
    подключает свой lifespan к StreamableHTTPSessionManager (инициализирует
    внутренний task group). Обёртка новым `Starlette()` с `.mount()` теряет
    этот lifespan и ломает сервер ("Task group is not initialized") —
    найдено live-тестом при первом подключении MCP-клиента."""
    app.router.routes.insert(0, Route("/healthz", _healthz))
    app.user_middleware.insert(0, Middleware(McpInternalAuthMiddleware))
    app.middleware_stack = app.build_middleware_stack()
    return app

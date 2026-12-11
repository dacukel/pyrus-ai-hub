"""HTTP security headers (см. раздел AO Этапа E). Текст задач Pyrus —
недоверенные данные: CSP запрещает inline-скрипты и внешние источники."""

from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        # GATE E.4C.2, раздел 12: общие заголовки НЕ перебивают те, что
        # маршрут выставил осознанно. Точке выдачи артефакта нужен
        # Referrer-Policy: no-referrer — сама ссылка является секретом и не
        # должна утечь в Referer стороннего сайта, — и Cache-Control:
        # no-store. Безусловная перезапись молча ослабляла первый.
        defaults = {
            "Content-Security-Policy": _CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
            "X-Frame-Options": "DENY",
        }
        for header, value in defaults.items():
            response.headers.setdefault(header, value)
        return response

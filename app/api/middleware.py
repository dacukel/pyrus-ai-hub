import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.logging import get_logger
from app.core.metrics import HTTP_REQUEST_DURATION_SECONDS, HTTP_REQUESTS_TOTAL

logger = get_logger(__name__)


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Присваивает request_id, логирует запрос и обновляет метрики Prometheus."""

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()
        route_path = request.url.path

        try:
            response = await call_next(request)
        except Exception:
            duration = time.perf_counter() - start
            HTTP_REQUESTS_TOTAL.labels(
                method=request.method, path=route_path, status_code="500"
            ).inc()
            HTTP_REQUEST_DURATION_SECONDS.labels(
                method=request.method, path=route_path
            ).observe(duration)
            logger.error(
                "http_request_failed",
                request_id=request_id,
                method=request.method,
                path=route_path,
                duration_ms=round(duration * 1000, 2),
            )
            raise

        duration = time.perf_counter() - start
        HTTP_REQUESTS_TOTAL.labels(
            method=request.method, path=route_path, status_code=str(response.status_code)
        ).inc()
        HTTP_REQUEST_DURATION_SECONDS.labels(method=request.method, path=route_path).observe(
            duration
        )
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "http_request",
            request_id=request_id,
            method=request.method,
            path=route_path,
            status_code=response.status_code,
            duration_ms=round(duration * 1000, 2),
        )
        return response

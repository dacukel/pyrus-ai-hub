from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.middleware import RequestContextMiddleware
from app.api.routes.analysis import router as analysis_router
from app.api.routes.analytics_api import router as analytics_api_router
from app.api.routes.health import router as health_router
from app.api.routes.openai import router as openai_router
from app.api.routes.pyrus import router as pyrus_router
from app.api.routes.search import router as search_api_router
from app.api.routes.sync import router as sync_router
from app.api.routes.tasks_api import router as tasks_api_router
from app.api.routes.v2_business import router as v2_business_router
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.web.deps import WebAuthRequired
from app.web.routes_access import router as web_access_router
from app.web.routes_analytics import router as web_analytics_router
from app.web.routes_artifacts import router as web_artifacts_router
from app.web.routes_auth import router as web_auth_router
from app.web.routes_export import router as web_export_router
from app.web.routes_g5 import router as web_g5_router
from app.web.routes_pages import router as web_pages_router
from app.web.routes_reviews import router as web_reviews_router
from app.web.routes_search import router as web_search_router
from app.web.security_headers import SecurityHeadersMiddleware
from app.web.templates import templates

settings = get_settings()
configure_logging(settings.log_level)
logger = get_logger(__name__)

_STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"

_ERROR_CODES_BY_STATUS = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "invalid_request",
    429: "rate_limited",
}


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    logger.info(
        "app_startup",
        app_env=settings.app_env,
        read_only_mode=settings.read_only_mode,
        pyrus_configured=settings.is_pyrus_configured,
        openai_configured=settings.is_openai_configured,
    )
    yield
    logger.info("app_shutdown")


app = FastAPI(
    title="Pyrus AI Hub",
    description="Внутренний сервис синхронизации и ИИ-анализа задач Pyrus",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestContextMiddleware)

if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

app.include_router(health_router)
app.include_router(pyrus_router)
app.include_router(sync_router)
app.include_router(openai_router)
app.include_router(analysis_router)
app.include_router(search_api_router)
app.include_router(tasks_api_router)
app.include_router(analytics_api_router)
app.include_router(v2_business_router)
app.include_router(web_auth_router)
app.include_router(web_pages_router)
app.include_router(web_search_router)
app.include_router(web_analytics_router)
app.include_router(web_reviews_router)
app.include_router(web_export_router)
app.include_router(web_artifacts_router)
app.include_router(web_g5_router)
app.include_router(web_access_router)


@app.exception_handler(WebAuthRequired)
async def _web_auth_required_handler(request: Request, exc: WebAuthRequired) -> RedirectResponse:
    return RedirectResponse(f"/login?next={exc.next_path}", status_code=303)


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):  # type: ignore[no-untyped-def]
    request_id = getattr(request.state, "request_id", None)
    if request.url.path.startswith("/api/"):
        code = getattr(exc, "code", None) or _ERROR_CODES_BY_STATUS.get(exc.status_code, "error")
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": code,
                    "message": str(exc.detail),
                    "request_id": request_id,
                }
            },
            headers=getattr(exc, "headers", None) or {},
        )
    return templates.TemplateResponse(
        request,
        "error.html",
        {"status_code": exc.status_code, "message": str(exc.detail)},
        status_code=exc.status_code,
    )

from typing import Annotated

import redis
from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.metrics import render_metrics
from app.core.version import VersionInfo, get_version_info

router = APIRouter(tags=["health"])
logger = get_logger(__name__)


@router.get("/healthz")
def healthz() -> dict[str, str]:
    """Проверка того, что процесс API запущен. Не зависит от внешних систем."""
    return {"status": "ok"}


@router.get("/version")
def version() -> VersionInfo:
    """Раздел 7 Этапа G6.4: только GIT_COMMIT/BUILD_TIMESTAMP/APP_VERSION —
    без секретов. Используется smoke test'ом для сравнения api/worker/beat
    (worker/beat не HTTP-серверы — сверяются через `python -m app.cli
    version`, см. scripts/smoke_test.sh)."""
    return get_version_info()


@router.get("/readyz")
def readyz(
    response: Response,
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, object]:
    """Проверка готовности: доступность PostgreSQL и Redis."""
    checks: dict[str, str] = {}
    all_ok = True

    try:
        db.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["postgres"] = "error"
        all_ok = False
        logger.warning("readyz_postgres_failed", error=str(exc))

    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3)
        client.ping()
        client.close()
        checks["redis"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["redis"] = "error"
        all_ok = False
        logger.warning("readyz_redis_failed", error=str(exc))

    response.status_code = 200 if all_ok else 503
    return {"status": "ok" if all_ok else "error", "checks": checks}


@router.get("/metrics")
def metrics() -> Response:
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)

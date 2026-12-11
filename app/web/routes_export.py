import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.db.models.audit import AuditLog
from app.db.models.user import User
from app.services.search_query import export_rows
from app.web.deps import require_web_user
from app.web.errors import RateLimitedError
from app.web.export import build_csv, build_json, build_xlsx
from app.web.ratelimit import check_rate_limit
from app.web.request_context import client_ip, get_redis
from app.web.routes_search import filters_from_request

router = APIRouter(tags=["web-export"])

_CONTENT_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "json": "application/json; charset=utf-8",
}
_BUILDERS = {"csv": build_csv, "xlsx": build_xlsx, "json": build_json}


@router.get("/export")
def export_tasks(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    redis_client: Annotated[Any, Depends(get_redis)],
    ip: Annotated[str, Depends(client_ip)],
) -> Response:
    allowed, _ = check_rate_limit(
        redis_client,
        scope="export",
        identifier=f"{user.username}:{ip}",
        limit=settings.rate_limit_export_per_minute,
        window_seconds=60,
    )
    if not allowed:
        raise RateLimitedError(60)

    fmt = request.query_params.get("format", "csv").lower()
    if fmt not in _BUILDERS:
        fmt = "csv"

    filters = filters_from_request(request)
    rows = export_rows(db, filters, settings.export_max_rows)
    body = _BUILDERS[fmt](rows)

    db.add(
        AuditLog(
            actor=user.username,
            action="export",
            entity_type="task_export",
            entity_id=None,
            details_json={"format": fmt, "row_count": len(rows), "filters": dict(request.query_params)},
            ip_address=ip,
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()

    filename = f"pyrus-ai-hub-export.{fmt}"
    return Response(
        content=body,
        media_type=_CONTENT_TYPES[fmt],
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

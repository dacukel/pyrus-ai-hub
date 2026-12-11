from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.db.models.source import PyrusSource
from app.db.models.user import User
from app.services import analytics as analytics_service
from app.web.deps import require_web_user
from app.web.routes_search import filters_from_request
from app.web.templates import templates

router = APIRouter(tags=["web-analytics"])


@router.get("/analytics")
def analytics_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    filters = filters_from_request(request)
    summary = analytics_service.get_summary(db, filters)
    distributions = analytics_service.get_distributions(db, filters)
    timeseries = analytics_service.get_timeseries(db, filters)
    data_quality = analytics_service.get_data_quality_report(db, filters)
    sources = db.execute(select(PyrusSource).order_by(PyrusSource.name)).scalars().all()

    source_name = None
    if filters.source_id is not None:
        source = db.get(PyrusSource, filters.source_id)
        source_name = source.name if source else None

    return templates.TemplateResponse(
        request,
        "analytics.html",
        {
            "current_user": user,
            "active_nav": "analytics",
            "summary": summary,
            "distributions": distributions,
            "timeseries": timeseries,
            "data_quality": data_quality,
            "sources": sources,
            "filters": filters,
            "source_name": source_name,
            "query_params": dict(request.query_params),
        },
    )

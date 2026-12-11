"""Read-only аналитика поверх validated analysis_results (см. раздел S).

Фильтры согласованы с /search (те же имена параметров). Никогда не
инициирует новый запрос к OpenAI — чистые SQL-агрегации."""

import dataclasses
import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.services import analytics as analytics_service
from app.services.search_query import SearchFilters
from app.web.deps import ApiAccess, get_api_access

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])


def _filters_from_query(
    access: ApiAccess,
    source_id: int | None,
    form_id: int | None,
    created_from: datetime.datetime | None,
    created_to: datetime.datetime | None,
    modified_from: datetime.datetime | None,
    modified_to: datetime.datetime | None,
) -> SearchFilters:
    return SearchFilters(
        source_id=source_id,
        form_id=form_id,
        created_from=created_from,
        created_to=created_to,
        modified_from=modified_from,
        modified_to=modified_to,
        chat_visible_only=access.chat_visible_only,
    )


@router.get("/summary", operation_id="getAnalyticsSummary")
def analytics_summary(
    db: Annotated[Session, Depends(db_session_dependency)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
    source_id: int | None = None,
    form_id: int | None = None,
    created_from: datetime.datetime | None = None,
    created_to: datetime.datetime | None = None,
    modified_from: datetime.datetime | None = None,
    modified_to: datetime.datetime | None = None,
) -> dict[str, Any]:
    filters = _filters_from_query(
        access, source_id, form_id, created_from, created_to, modified_from, modified_to
    )
    summary = analytics_service.get_summary(db, filters)
    return dataclasses.asdict(summary)


@router.get("/distributions", operation_id="getAnalyticsDistributions")
def analytics_distributions(
    db: Annotated[Session, Depends(db_session_dependency)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
    source_id: int | None = None,
    form_id: int | None = None,
    created_from: datetime.datetime | None = None,
    created_to: datetime.datetime | None = None,
    modified_from: datetime.datetime | None = None,
    modified_to: datetime.datetime | None = None,
) -> dict[str, Any]:
    filters = _filters_from_query(
        access, source_id, form_id, created_from, created_to, modified_from, modified_to
    )
    return analytics_service.get_distributions(db, filters)


@router.get("/timeseries", operation_id="getAnalyticsTimeseries")
def analytics_timeseries(
    db: Annotated[Session, Depends(db_session_dependency)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
    source_id: int | None = None,
    form_id: int | None = None,
    created_from: datetime.datetime | None = None,
    created_to: datetime.datetime | None = None,
    modified_from: datetime.datetime | None = None,
    modified_to: datetime.datetime | None = None,
) -> dict[str, Any]:
    filters = _filters_from_query(
        access, source_id, form_id, created_from, created_to, modified_from, modified_to
    )
    return {"points": analytics_service.get_timeseries(db, filters)}


@router.get("/data-quality", operation_id="getAnalyticsDataQuality")
def analytics_data_quality(
    db: Annotated[Session, Depends(db_session_dependency)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
    source_id: int | None = None,
    form_id: int | None = None,
    created_from: datetime.datetime | None = None,
    created_to: datetime.datetime | None = None,
    modified_from: datetime.datetime | None = None,
    modified_to: datetime.datetime | None = None,
) -> dict[str, Any]:
    filters = _filters_from_query(
        access, source_id, form_id, created_from, created_to, modified_from, modified_to
    )
    return analytics_service.get_data_quality_report(db, filters)

"""Read-only search API — безопасное integration-представление.

Доступен и авторизованному Web UI (cookie-сессия), и будущему внешнему
клиенту (integration API key, Bearer). Для integration-режима подмешивается
chat_visible=true (см. app.web.deps.get_api_access). Никогда не возвращает
normalized_payload/encrypted_raw_payload/person objects/секреты — только
allowlisted-и-redacted содержимое, уже обработанное search index.
"""

import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.services.search_query import MAX_LIMIT, SearchFilters, search_tasks
from app.web.deps import ApiAccess, get_api_access
from app.web.errors import RateLimitedError
from app.web.ratelimit import RateLimitExceededError, enforce_rate_limit
from app.web.request_context import client_ip, get_redis

router = APIRouter(prefix="/api/v1", tags=["search"])


def _serialize_item(item: Any, settings: Settings) -> dict[str, Any]:
    return {
        "task_id": item.pyrus_task_id,
        "title": item.title,
        "source_id": item.source_id,
        "source_name": item.source_name,
        "create_date": item.create_date.isoformat() if item.create_date else None,
        "last_modified_date": (
            item.last_modified_date.isoformat() if item.last_modified_date else None
        ),
        "pyrus_step": item.current_step,
        "request_type": item.request_type,
        "category": item.category,
        "priority": item.priority,
        "status": item.status,
        "confidence": item.confidence,
        "analysis_status": item.analysis_job_status,
        "has_analysis": item.has_analysis,
        "analysis_stale": item.analysis_is_stale,
        "snippet": str(item.snippet_html) if item.snippet_html else None,
        "pyrus_url": settings.pyrus_task_url(item.pyrus_task_id),
    }


@router.get("/search", operation_id="searchTasks")
def search_tasks_endpoint(
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
    request_ip: Annotated[str, Depends(client_ip)],
    redis_client: Annotated[Any, Depends(get_redis)],
    q: str | None = None,
    source_id: int | None = None,
    form_id: int | None = None,
    created_from: datetime.datetime | None = None,
    created_to: datetime.datetime | None = None,
    modified_from: datetime.datetime | None = None,
    modified_to: datetime.datetime | None = None,
    request_type: str | None = None,
    category: str | None = None,
    priority: str | None = None,
    status: str | None = None,
    risk_flag: str | None = None,
    data_sufficient: bool | None = None,
    has_analysis: bool | None = None,
    analysis_status: str | None = None,
    analysis_stale: bool | None = None,
    confidence_min: float | None = Query(default=None, ge=0, le=1),
    confidence_max: float | None = Query(default=None, ge=0, le=1),
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0),
    sort: str = "relevance",
) -> dict[str, Any]:
    try:
        enforce_rate_limit(
            redis_client,
            scope="integration" if access.mode == "integration" else "search",
            identifier=request_ip,
            limit=(
                settings.rate_limit_integration_per_minute
                if access.mode == "integration"
                else settings.rate_limit_search_per_minute
            ),
            window_seconds=60,
        )
    except RateLimitExceededError as exc:
        raise RateLimitedError(exc.retry_after_seconds) from exc

    filters = SearchFilters(
        q=q,
        source_id=source_id,
        form_id=form_id,
        created_from=created_from,
        created_to=created_to,
        modified_from=modified_from,
        modified_to=modified_to,
        request_type=request_type,
        category=category,
        priority=priority,
        status=status,
        risk_flag=risk_flag,
        data_sufficient=data_sufficient,
        has_analysis=has_analysis,
        analysis_status=analysis_status,
        analysis_stale=analysis_stale,
        confidence_min=confidence_min,
        confidence_max=confidence_max,
        chat_visible_only=access.chat_visible_only,
        limit=min(limit, MAX_LIMIT),
        offset=offset,
        sort=sort,
    )
    page = search_tasks(db, filters)
    return {
        "items": [_serialize_item(item, settings) for item in page.items],
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
        "has_more": page.has_more,
        "coverage": {
            "matched": page.coverage.matched,
            "analyzed": page.coverage.analyzed,
            "percent": page.coverage.percent,
        },
    }

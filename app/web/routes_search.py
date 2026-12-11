import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.db.models.analysis import AnalysisJob, AnalysisResult
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask
from app.db.models.user import User
from app.services.field_allowlist import FieldAllowlistNotFoundError, get_form_allowlist
from app.services.search_query import MAX_LIMIT, SearchFilters, search_tasks
from app.web.deps import require_web_user
from app.web.templates import templates

router = APIRouter(tags=["web-search"])


def _parse_date(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=datetime.UTC)
    except ValueError:
        return None


def filters_from_request(request: Request) -> SearchFilters:
    qp = request.query_params

    def _int(name: str) -> int | None:
        raw = qp.get(name)
        return int(raw) if raw and raw.isdigit() else None

    def _float(name: str) -> float | None:
        raw = qp.get(name)
        try:
            return float(raw) if raw else None
        except ValueError:
            return None

    def _bool(name: str) -> bool | None:
        raw = qp.get(name)
        if raw in ("true", "1"):
            return True
        if raw in ("false", "0"):
            return False
        return None

    return SearchFilters(
        q=qp.get("q") or None,
        source_id=_int("source_id"),
        form_id=_int("form_id"),
        created_from=_parse_date(qp.get("created_from")),
        created_to=_parse_date(qp.get("created_to")),
        modified_from=_parse_date(qp.get("modified_from")),
        modified_to=_parse_date(qp.get("modified_to")),
        request_type=qp.get("request_type") or None,
        category=qp.get("category") or None,
        priority=qp.get("priority") or None,
        status=qp.get("status") or None,
        risk_flag=qp.get("risk_flag") or None,
        data_sufficient=_bool("data_sufficient"),
        has_analysis=_bool("has_analysis"),
        analysis_status=qp.get("analysis_status") or None,
        analysis_stale=_bool("analysis_stale"),
        confidence_min=_float("confidence_min"),
        confidence_max=_float("confidence_max"),
        limit=min(_int("limit") or 20, MAX_LIMIT),
        offset=_int("offset") or 0,
        sort=qp.get("sort") or "relevance",
    )


@router.get("/search")
def search_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    filters = filters_from_request(request)
    page = search_tasks(db, filters)
    sources = db.execute(select(PyrusSource).order_by(PyrusSource.name)).scalars().all()
    return templates.TemplateResponse(
        request,
        "search.html",
        {
            "current_user": user,
            "active_nav": "search",
            "page": page,
            "filters": filters,
            "sources": sources,
            "query_params": dict(request.query_params),
        },
    )


@router.get("/tasks")
def tasks_page(
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
) -> Any:
    limit = int(request.query_params.get("limit") or 20)
    offset = int(request.query_params.get("offset") or 0)
    filters = SearchFilters(limit=min(limit, MAX_LIMIT), offset=offset, sort="newest")
    page = search_tasks(db, filters)
    return templates.TemplateResponse(
        request,
        "tasks.html",
        {"current_user": user, "active_nav": "tasks", "page": page},
    )


@router.get("/tasks/{pyrus_task_id}")
def task_detail_page(
    pyrus_task_id: int,
    request: Request,
    db: Annotated[Session, Depends(db_session_dependency)],
    user: Annotated[User, Depends(require_web_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Any:
    task = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()
    if task is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"current_user": user, "status_code": 404, "message": f"Задача {pyrus_task_id} не найдена локально"},
            status_code=404,
        )

    comments = db.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id).order_by(PyrusComment.create_date)
    ).scalars().all()

    jobs = db.execute(
        select(AnalysisJob).where(AnalysisJob.task_id == task.id).order_by(AnalysisJob.id.desc())
    ).scalars().all()
    current_result = db.execute(
        select(AnalysisResult).where(
            AnalysisResult.task_id == task.id, AnalysisResult.is_stale.is_(False)
        )
    ).scalar_one_or_none()
    other_results = db.execute(
        select(AnalysisResult)
        .where(AnalysisResult.task_id == task.id, AnalysisResult.is_stale.is_(True))
        .order_by(AnalysisResult.id.desc())
    ).scalars().all()

    raw_fields = task.normalized_payload.get("fields", []) if task.normalized_payload else []
    allowlisted_ids: set[int] = set()
    try:
        allowlist = get_form_allowlist(task.form_id)
        allowlisted_ids = {f["id"] for f in allowlist.get("allowed_form_fields", [])}
    except FieldAllowlistNotFoundError:
        allowlist = None

    is_stale = False
    if current_result is not None:
        job = db.get(AnalysisJob, current_result.job_id)
        is_stale = job is not None and job.last_modified_date != task.last_modified_date

    return templates.TemplateResponse(
        request,
        "task_detail.html",
        {
            "current_user": user,
            "active_nav": "search",
            "task": task,
            "comments": comments,
            "jobs": jobs,
            "current_result": current_result,
            "other_results": other_results,
            "raw_fields": raw_fields,
            "allowlisted_ids": allowlisted_ids,
            "allowlist_configured": allowlist is not None,
            "is_stale": is_stale,
            "pyrus_url": settings.pyrus_task_url(pyrus_task_id),
        },
    )

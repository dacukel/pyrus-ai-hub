from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.db.enums import AnalysisJobStatus
from app.db.models.analysis import AnalysisJob
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.analysis.analyzer import (
    RESUMABLE_JOB_STATUSES,
    RETRY_ELIGIBLE_JOB_STATUSES,
    get_or_create_job,
)
from app.services.analysis.profiles import get_or_create_service_desk_profile
from app.tasks.analysis_tasks import run_analysis_task
from app.web.deps import ApiAccess, require_admin_session_api

router = APIRouter(prefix="/api/v1", tags=["analysis"])

MAX_BULK_LIMIT = 100


def _serialize_job(job: AnalysisJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "task_id": job.task_id,
        "profile_id": job.profile_id,
        "status": job.status.value,
        "escalated": job.escalated,
        "retry_count": job.retry_count,
        "redaction_report": job.redaction_report,
        "error": job.error,
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
    }


def _get_task_by_pyrus_id(db: Session, pyrus_task_id: int) -> PyrusTask:
    task = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()
    if task is None:
        raise HTTPException(
            status_code=404, detail=f"Задача pyrus_task_id={pyrus_task_id} не найдена локально"
        )
    return task


@router.post("/tasks/{pyrus_task_id}/analyze", status_code=202)
def analyze_task(
    pyrus_task_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    task = _get_task_by_pyrus_id(db, pyrus_task_id)
    profile = get_or_create_service_desk_profile(db)
    job, created = get_or_create_job(db, task, profile)
    if created or job.status in RESUMABLE_JOB_STATUSES:
        run_analysis_task.delay(job.id)
    return _serialize_job(job)


class BulkAnalyzeRequest(BaseModel):
    source_id: int
    limit: int = Field(default=5, ge=1, le=MAX_BULK_LIMIT)


@router.post("/analysis/bulk", status_code=202)
def analyze_bulk(
    request: BulkAnalyzeRequest,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    tasks = db.execute(
        select(PyrusTask)
        .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
        .where(PyrusTaskSource.source_id == request.source_id)
        .order_by(PyrusTask.id)
        .limit(request.limit)
    ).scalars().all()
    profile = get_or_create_service_desk_profile(db)

    job_ids: list[int] = []
    for task in tasks:
        job, created = get_or_create_job(db, task, profile)
        if created or job.status in RESUMABLE_JOB_STATUSES:
            run_analysis_task.delay(job.id)
        job_ids.append(job.id)

    return {
        "source_id": request.source_id,
        "requested_limit": request.limit,
        "tasks_matched": len(tasks),
        "job_ids": job_ids,
    }


@router.get("/analysis/jobs")
def list_jobs(
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    query = select(AnalysisJob).order_by(AnalysisJob.id.desc()).limit(min(limit, 200))
    if status is not None:
        query = query.where(AnalysisJob.status == status)
    jobs = db.execute(query).scalars().all()
    return [_serialize_job(job) for job in jobs]


@router.get("/analysis/jobs/{job_id}")
def get_job(
    job_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    job = db.get(AnalysisJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"AnalysisJob id={job_id} не найден")
    return _serialize_job(job)


@router.post("/analysis/jobs/{job_id}/retry", status_code=202)
def retry_job(
    job_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    job = db.get(AnalysisJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"AnalysisJob id={job_id} не найден")
    if job.status not in RETRY_ELIGIBLE_JOB_STATUSES:
        raise HTTPException(
            status_code=409, detail=f"Job в статусе '{job.status.value}' не подлежит retry"
        )
    job.status = AnalysisJobStatus.PENDING
    job.error = None
    db.commit()
    run_analysis_task.delay(job.id)
    return _serialize_job(job)


# GET /tasks/{pyrus_task_id}/analysis ранее жил здесь (без аутентификации,
# полный result_json). На Этапе E заменён безопасным
# app.api.routes.tasks_api::get_task_analysis_safe (та же path — требует
# аутентификации, фильтрует chat_visible для integration-режима).

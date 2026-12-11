import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.db.models.sync import SyncRun
from app.services.sync import incremental as incremental_service
from app.services.sync.forms import UnresolvableSourceError, create_historical_run
from app.tasks.sync_tasks import run_sync_task
from app.web.deps import ApiAccess, require_admin_session_api

router = APIRouter(prefix="/api/v1/sync", tags=["sync"])


class HistoricalSyncRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    source_id: int
    date_from: datetime.date | None = Field(default=None, alias="from")
    date_to: datetime.date | None = Field(default=None, alias="to")
    page_size: int = Field(default=1000, ge=1, le=20000)
    include_archived: bool = False
    max_tasks: int | None = Field(default=None, ge=1)


class IncrementalSyncRequest(BaseModel):
    source_id: int
    page_size: int = Field(default=1000, ge=1, le=20000)
    include_archived: bool = False
    max_tasks: int | None = Field(default=None, ge=1)


def _serialize_run(run: SyncRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "source_id": run.source_id,
        "sync_type": run.sync_type.value,
        "window_start": run.window_start.isoformat() if run.window_start else None,
        "window_end": run.window_end.isoformat() if run.window_end else None,
        "cursor_last_id": run.cursor_last_id,
        "page_size": run.page_size,
        "include_archived": run.include_archived,
        "max_tasks": run.max_tasks,
        "status": run.status.value,
        "completeness": run.completeness.value,
        "received_count": run.received_count,
        "created_count": run.created_count,
        "updated_count": run.updated_count,
        "skipped_count": run.skipped_count,
        "error_count": run.error_count,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "error": run.error,
    }


@router.post("/historical", status_code=202)
def start_historical_sync(
    request: HistoricalSyncRequest,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    window_start = (
        datetime.datetime.combine(request.date_from, datetime.time.min, tzinfo=datetime.UTC)
        if request.date_from
        else None
    )
    window_end = (
        datetime.datetime.combine(request.date_to, datetime.time.max, tzinfo=datetime.UTC)
        if request.date_to
        else None
    )
    try:
        run = create_historical_run(
            db,
            request.source_id,
            window_start=window_start,
            window_end=window_end,
            page_size=request.page_size,
            include_archived=request.include_archived,
            max_tasks=request.max_tasks,
        )
    except UnresolvableSourceError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    run_sync_task.delay(run.id)
    return _serialize_run(run)


@router.post("/incremental", status_code=202)
def start_incremental_sync(
    request: IncrementalSyncRequest,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    try:
        run = incremental_service.create_incremental_run(
            db,
            request.source_id,
            page_size=request.page_size,
            include_archived=request.include_archived,
            max_tasks=request.max_tasks,
        )
    except UnresolvableSourceError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    run_sync_task.delay(run.id)
    return _serialize_run(run)


@router.get("/runs")
def list_runs(
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
    source_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    query = select(SyncRun).order_by(SyncRun.id.desc()).limit(min(limit, 200))
    if source_id is not None:
        query = query.where(SyncRun.source_id == source_id)
    runs = db.execute(query).scalars().all()
    return [_serialize_run(run) for run in runs]


@router.get("/runs/{run_id}")
def get_run(
    run_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    run = db.get(SyncRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"SyncRun id={run_id} не найден")
    return _serialize_run(run)


@router.post("/runs/{run_id}/resume", status_code=202)
def resume_run(
    run_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    _access: Annotated[ApiAccess, Depends(require_admin_session_api)],
) -> dict[str, Any]:
    run = db.get(SyncRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"SyncRun id={run_id} не найден")
    if run.status.value not in ("running", "partial", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"SyncRun id={run_id} в статусе '{run.status.value}' не подлежит resume",
        )
    run_sync_task.delay(run.id)
    return _serialize_run(run)

"""Read-only integration API для карточки задачи (см. раздел R Этапа E).

ВАЖНО: PyrusComment.text_redacted, несмотря на название, хранит СЫРОЙ текст
комментария (redaction применяется позже, on-the-fly, в payload_builder —
см. app/services/sync/forms.py:234). Эта поверхность — safe/integration —
поэтому здесь текст комментариев обязательно прогоняется через
RedactionService.redact() перед выдачей, как и в payload_builder.
Никогда не возвращает normalized_payload/encrypted_raw_payload/person objects.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies import db_session_dependency
from app.core.config import Settings, get_settings
from app.db.models.analysis import AnalysisResult
from app.db.models.search_document import TaskSearchDocument
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask
from app.services.field_allowlist import FieldAllowlistNotFoundError, get_form_allowlist
from app.services.redaction import RedactionService
from app.services.search_query import MAX_LIMIT, SearchFilters, search_tasks
from app.web.deps import ApiAccess, get_api_access
from app.web.errors import NotFoundApiError

router = APIRouter(prefix="/api/v1", tags=["tasks"])


def _find_document(db: Session, pyrus_task_id: int) -> TaskSearchDocument:
    doc = db.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()
    if doc is None:
        raise NotFoundApiError(f"Задача pyrus_task_id={pyrus_task_id} не найдена")
    return doc


def _check_chat_visible(db: Session, doc: TaskSearchDocument, access: ApiAccess) -> None:
    if not access.chat_visible_only:
        return
    if doc.primary_source_id is None:
        raise NotFoundApiError(f"Задача pyrus_task_id={doc.pyrus_task_id} не найдена")
    source = db.get(PyrusSource, doc.primary_source_id)
    if source is None or not source.chat_visible:
        raise NotFoundApiError(f"Задача pyrus_task_id={doc.pyrus_task_id} не найдена")


def _serialize_task(doc: TaskSearchDocument, source_name: str | None, settings: Settings) -> dict[str, Any]:
    return {
        "task_id": doc.pyrus_task_id,
        "title": doc.title,
        "source_id": doc.primary_source_id,
        "source_name": source_name,
        "form_id": doc.form_id,
        "is_archived": doc.is_archived,
        "create_date": doc.create_date.isoformat() if doc.create_date else None,
        "last_modified_date": doc.last_modified_date.isoformat() if doc.last_modified_date else None,
        "pyrus_step": doc.current_step,
        "request_type": doc.request_type,
        "category": doc.category,
        "priority": doc.priority,
        "status": doc.status,
        "confidence": doc.confidence,
        "has_analysis": doc.has_analysis,
        "analysis_status": doc.analysis_job_status,
        "analysis_stale": doc.analysis_is_stale,
        "pyrus_url": settings.pyrus_task_url(doc.pyrus_task_id),
    }


@router.get("/tasks", operation_id="listTasks")
def list_tasks(
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    filters = SearchFilters(
        chat_visible_only=access.chat_visible_only,
        limit=min(max(limit, 1), MAX_LIMIT),
        offset=max(offset, 0),
        sort="newest",
    )
    page = search_tasks(db, filters)
    return {
        "items": [
            {
                "task_id": item.pyrus_task_id,
                "title": item.title,
                "source_name": item.source_name,
                "last_modified_date": (
                    item.last_modified_date.isoformat() if item.last_modified_date else None
                ),
                "status": item.status,
                "priority": item.priority,
                "has_analysis": item.has_analysis,
            }
            for item in page.items
        ],
        "total": page.total,
        "limit": page.limit,
        "offset": page.offset,
        "has_more": page.has_more,
    }


@router.get("/tasks/{pyrus_task_id}", operation_id="getTask")
def get_task(
    pyrus_task_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    settings: Annotated[Settings, Depends(get_settings)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
) -> dict[str, Any]:
    doc = _find_document(db, pyrus_task_id)
    _check_chat_visible(db, doc, access)
    source_name = None
    if doc.primary_source_id is not None:
        source = db.get(PyrusSource, doc.primary_source_id)
        source_name = source.name if source else None
    return _serialize_task(doc, source_name, settings)


@router.get("/tasks/{pyrus_task_id}/analysis", operation_id="getTaskAnalysis")
def get_task_analysis_safe(
    pyrus_task_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
) -> dict[str, Any]:
    doc = _find_document(db, pyrus_task_id)
    _check_chat_visible(db, doc, access)

    task = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()
    if task is None or not doc.has_analysis:
        return {"task_id": pyrus_task_id, "has_analysis": False, "result": None}

    result = db.execute(
        select(AnalysisResult).where(
            AnalysisResult.task_id == task.id, AnalysisResult.is_stale.is_(False)
        )
    ).scalar_one_or_none()
    if result is None:
        return {"task_id": pyrus_task_id, "has_analysis": False, "result": None}

    data = result.result_json or {}
    return {
        "task_id": pyrus_task_id,
        "has_analysis": True,
        "is_stale": doc.analysis_is_stale,
        "confidence": result.confidence,
        "model": result.model,
        "created_at": result.created_at.isoformat(),
        "result": {
            "summary": data.get("summary"),
            "request_type": data.get("request_type"),
            "category": data.get("category"),
            "priority": data.get("priority"),
            "status": data.get("status"),
            "problem_statement": data.get("problem_statement"),
            "result": data.get("result"),
            "root_cause": data.get("root_cause"),
            "blockers": data.get("blockers"),
            "next_actions": data.get("next_actions"),
            "risk_flags": data.get("risk_flags"),
            "data_quality": data.get("data_quality"),
        },
    }


@router.get("/tasks/{pyrus_task_id}/timeline", operation_id="getTaskTimeline")
def get_task_timeline(
    pyrus_task_id: int,
    db: Annotated[Session, Depends(db_session_dependency)],
    access: Annotated[ApiAccess, Depends(get_api_access)],
) -> dict[str, Any]:
    doc = _find_document(db, pyrus_task_id)
    _check_chat_visible(db, doc, access)

    task = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundApiError(f"Задача pyrus_task_id={pyrus_task_id} не найдена")

    try:
        allowlist = get_form_allowlist(task.form_id)
        included_event_types = set(allowlist.get("comment_event_types_included", ["comment"]))
    except FieldAllowlistNotFoundError:
        included_event_types = set()

    comments = db.execute(
        select(PyrusComment)
        .where(PyrusComment.task_id == task.id)
        .order_by(PyrusComment.create_date)
    ).scalars().all()

    redactor = RedactionService()
    events = []
    for comment in comments:
        is_text_comment = comment.event_type in included_event_types
        text = redactor.redact(comment.text_redacted) if is_text_comment else None
        events.append(
            {
                "event_type": comment.event_type,
                "date": comment.create_date.isoformat() if comment.create_date else None,
                "text": text,
            }
        )
    return {"task_id": pyrus_task_id, "events": events}

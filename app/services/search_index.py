"""Строит и обновляет task_search_documents — один документ полнотекстового
поиска на задачу (см. docs/ARCHITECTURE.md, Этап E).

Источник текста — тот же конвейер allowlist+redaction, что используется для
OpenAI (app.services.payload_builder.build_ai_payload): индекс не должен
содержать больше данных, чем модель уже видела. AI-текст добавляется в
индекс только из АКТУАЛЬНОГО (is_stale=False) успешного результата —
validation_failed/устаревшие результаты не участвуют в поиске по AI-полям.
"""

import datetime
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models.analysis import AnalysisJob, AnalysisResult
from app.db.models.search_document import TaskSearchDocument
from app.db.models.task import PyrusComment, PyrusTask, PyrusTaskSource
from app.services.field_allowlist import FieldAllowlistNotFoundError
from app.services.payload_builder import build_ai_payload


def _latest_job_status(db: Session, task_id: int) -> str | None:
    job = db.execute(
        select(AnalysisJob)
        .where(AnalysisJob.task_id == task_id)
        .order_by(AnalysisJob.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return job.status.value if job else None


def _current_result(db: Session, task_id: int) -> AnalysisResult | None:
    return db.execute(
        select(AnalysisResult).where(
            AnalysisResult.task_id == task_id, AnalysisResult.is_stale.is_(False)
        )
    ).scalar_one_or_none()


def _build_field_text(task: PyrusTask, comments: Sequence[PyrusComment]) -> tuple[str, str | None]:
    """Возвращает (текст для индекса, заголовок). Пустая строка, если для
    формы задачи нет field allowlist (индексируются только метаданные —
    задачу всё ещё можно найти по точному Pyrus ID)."""
    try:
        payload, _ = build_ai_payload(task, comments)
    except FieldAllowlistNotFoundError:
        return "", None

    parts: list[str] = []
    title: str | None = None
    for value in payload.get("fields", {}).values():
        if isinstance(value, str) and value:
            parts.append(value)
            if title is None:
                title = value[:500]
    for comment in payload.get("comments", []):
        text_value = comment.get("text")
        if isinstance(text_value, str) and text_value:
            parts.append(text_value)
    return "\n".join(parts), title


def _is_result_stale(db: Session, task: PyrusTask, result: AnalysisResult | None) -> bool:
    """Задача изменилась в Pyrus после того, как был получен текущий результат
    анализа (новый AnalysisJob для актуального last_modified_date ещё не
    создан/не завершён) — результат больше не отражает текущее содержание
    задачи."""
    if result is None:
        return False
    job = db.get(AnalysisJob, result.job_id)
    if job is None:
        return False
    return job.last_modified_date != task.last_modified_date


def _build_ai_text(result: AnalysisResult | None) -> str:
    if result is None:
        return ""
    data = result.result_json or {}
    parts: list[str] = []
    for key in ("summary", "problem_statement", "result", "root_cause"):
        value = data.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    for key in ("blockers", "next_actions"):
        value = data.get(key)
        if isinstance(value, list):
            parts.extend(item for item in value if isinstance(item, str) and item)
    return "\n".join(parts)


def reindex_task(db: Session, task: PyrusTask) -> None:
    comments = db.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id)
    ).scalars().all()

    field_text, title = _build_field_text(task, comments)
    result = _current_result(db, task.id)
    ai_text = _build_ai_text(result)
    text_content = "\n".join(part for part in (field_text, ai_text) if part)

    primary_source_id = db.execute(
        select(PyrusTaskSource.source_id)
        .where(PyrusTaskSource.task_id == task.id)
        .order_by(PyrusTaskSource.id)
        .limit(1)
    ).scalar_one_or_none()

    result_json: dict[str, Any] = result.result_json if result else {}
    data_quality = result_json.get("data_quality") if result else None
    # Все db.execute()/db.get() ниже выполняются ДО создания/изменения doc: если
    # запустить их между db.add(doc) и заполнением обязательных полей, autoflush
    # попытается вставить ещё не полностью заполненную строку и упадёт на
    # NOT NULL constraint (indexed_at) — обнаружено тестом Этапа E.
    analysis_job_status = _latest_job_status(db, task.id)
    analysis_is_stale = _is_result_stale(db, task, result)

    doc = db.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.task_id == task.id)
    ).scalar_one_or_none()
    if doc is None:
        doc = TaskSearchDocument(task_id=task.id, pyrus_task_id=task.pyrus_task_id)
        db.add(doc)

    doc.pyrus_task_id = task.pyrus_task_id
    doc.primary_source_id = primary_source_id
    doc.form_id = task.form_id
    doc.is_archived = task.is_archived
    doc.create_date = task.create_date
    doc.last_modified_date = task.last_modified_date
    doc.current_step = task.current_step
    doc.title = title
    doc.text_content = text_content
    doc.has_analysis = result is not None
    doc.analysis_job_status = analysis_job_status
    doc.analysis_is_stale = analysis_is_stale
    doc.request_type = result_json.get("request_type") if result else None
    doc.category = result_json.get("category") if result else None
    doc.priority = result_json.get("priority") if result else None
    doc.status = result_json.get("status") if result else None
    doc.risk_flags = list(result_json.get("risk_flags") or []) if result else []
    doc.data_sufficient = data_quality.get("sufficient") if isinstance(data_quality, dict) else None
    doc.confidence = result.confidence if result else None
    doc.indexed_at = datetime.datetime.now(tz=datetime.UTC)
    db.flush()

    db.execute(
        text(
            "UPDATE task_search_documents SET search_vector = "
            "to_tsvector('russian', :text_content) || to_tsvector('simple', :text_content) "
            "WHERE id = :doc_id"
        ),
        {"text_content": text_content, "doc_id": doc.id},
    )
    db.commit()


def reindex_all(
    db: Session, *, source_id: int | None = None, task_id: int | None = None
) -> dict[str, int]:
    """task_id здесь — pyrus_task_id (внешний), как во всём остальном CLI."""
    query = select(PyrusTask).order_by(PyrusTask.id)
    if task_id is not None:
        query = query.where(PyrusTask.pyrus_task_id == task_id)
    if source_id is not None:
        query = query.join(
            PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id
        ).where(PyrusTaskSource.source_id == source_id)

    tasks = db.execute(query).scalars().all()
    for task in tasks:
        reindex_task(db, task)
    return {"tasks_indexed": len(tasks)}

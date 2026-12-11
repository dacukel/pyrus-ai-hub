"""Этап G3, раздел G3B-7/19: «Покажи только нерешённые задачи» должно
использовать фактическое Pyrus is_closed (is_archived=False), а НЕ
AI-статус (TaskSearchDocument.status, из AnalysisResult) — AI-анализ может
отсутствовать, быть устаревшим или семантически не совпадать с фактом
открытости задачи в Pyrus."""

import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.search_document import TaskSearchDocument
from app.db.models.task import PyrusTask
from app.services import search_index
from app.services.search_query import SearchFilters, search_tasks


def _make_task(db: Session, *, is_archived: bool, ai_status: str | None) -> PyrusTask:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 900_000_000 + 1_000_000_000,
        form_id=1,
        normalized_payload={"fields": []},
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=is_archived,
    )
    db.add(task)
    db.commit()
    search_index.reindex_task(db, task)
    if ai_status is not None:
        doc = db.execute(
            select(TaskSearchDocument).where(TaskSearchDocument.task_id == task.id)
        ).scalar_one()
        doc.status = ai_status
        db.commit()
    return task


def test_unresolved_filter_uses_factual_state_not_ai_status(db_session: Session) -> None:
    open_no_ai = _make_task(db_session, is_archived=False, ai_status=None)
    open_with_resolved_ai_status = _make_task(db_session, is_archived=False, ai_status="resolved")
    closed_no_ai = _make_task(db_session, is_archived=True, ai_status=None)
    closed_with_pending_ai_status = _make_task(db_session, is_archived=True, ai_status="pending_review")

    page = search_tasks(db_session, SearchFilters(is_archived=False, limit=100))
    returned_ids = {item.task_id for item in page.items}

    # Обе открытые задачи должны попасть — независимо от значения AI-статуса
    # (в т.ч. когда AI ошибочно/устаревше пометил задачу как "resolved").
    assert open_no_ai.id in returned_ids
    assert open_with_resolved_ai_status.id in returned_ids
    # Обе закрытые задачи должны быть исключены — независимо от AI-статуса.
    assert closed_no_ai.id not in returned_ids
    assert closed_with_pending_ai_status.id not in returned_ids


def test_closed_filter_returns_only_archived(db_session: Session) -> None:
    open_task = _make_task(db_session, is_archived=False, ai_status=None)
    closed_task = _make_task(db_session, is_archived=True, ai_status=None)

    page = search_tasks(db_session, SearchFilters(is_archived=True, limit=100))
    returned_ids = {item.task_id for item in page.items}

    assert closed_task.id in returned_ids
    assert open_task.id not in returned_ids


def test_no_is_archived_filter_returns_both(db_session: Session) -> None:
    open_task = _make_task(db_session, is_archived=False, ai_status=None)
    closed_task = _make_task(db_session, is_archived=True, ai_status=None)

    page = search_tasks(db_session, SearchFilters(limit=100))
    returned_ids = {item.task_id for item in page.items}

    assert open_task.id in returned_ids
    assert closed_task.id in returned_ids

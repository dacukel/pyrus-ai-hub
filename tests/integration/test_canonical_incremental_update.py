"""Этап G5C, раздел 22: incremental update — при подтверждении/отклонении
catalog mapping пересчитываются только задачи затронутого source_id."""

import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SourceType
from app.db.models.canonical import TaskFact
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.canonical.backfill import backfill_canonical_for_source


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _make_task(db: Session, source: PyrusSource) -> PyrusTask:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = _now()
    task = PyrusTask(
        pyrus_task_id=task_id, form_id=1, create_date=now, last_modified_date=now,
        current_step=1, first_seen_at=now, last_seen_at=now, is_archived=False,
        normalized_payload={"id": task_id, "fields": [], "comments": []},
    )
    db.add(task)
    db.flush()
    db.add(PyrusTaskSource(task_id=task.id, source_id=source.id))
    db.flush()
    return task


def test_incremental_update_only_touches_target_source(db_session: Session) -> None:
    source_a = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Source A",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    source_b = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Source B",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    db_session.add_all([source_a, source_b])
    db_session.flush()

    task_a = _make_task(db_session, source_a)
    task_b = _make_task(db_session, source_b)

    result = backfill_canonical_for_source(db_session, source_id=source_a.id)
    assert result.tasks_scanned == 1
    assert result.tasks_mapped == 1
    assert result.tasks_failed == 0

    fact_a = db_session.execute(select(TaskFact).where(TaskFact.task_id == task_a.id)).scalar_one_or_none()
    fact_b = db_session.execute(select(TaskFact).where(TaskFact.task_id == task_b.id)).scalar_one_or_none()
    assert fact_a is not None
    assert fact_b is None  # source_b не пересчитан


def test_incremental_update_is_idempotent(db_session: Session) -> None:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Idempotent Source",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    db_session.add(source)
    db_session.flush()
    task = _make_task(db_session, source)

    backfill_canonical_for_source(db_session, source_id=source.id)
    backfill_canonical_for_source(db_session, source_id=source.id)

    facts = db_session.execute(select(TaskFact).where(TaskFact.task_id == task.id)).scalars().all()
    assert len(facts) == 1


def test_incremental_update_empty_source_returns_zero(db_session: Session) -> None:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000), name="Empty Source",
        source_type=SourceType.FORM, business_domain="Тест", enabled=True,
    )
    db_session.add(source)
    db_session.flush()

    result = backfill_canonical_for_source(db_session, source_id=source.id)
    assert result.tasks_scanned == 0
    assert result.tasks_mapped == 0

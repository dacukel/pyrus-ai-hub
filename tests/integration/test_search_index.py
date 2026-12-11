import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.analysis import AnalysisJob, AnalysisProfile, AnalysisResult
from app.db.models.search_document import TaskSearchDocument
from app.db.models.task import PyrusTask
from app.services import search_index


def test_reindex_task_builds_document_from_allowlisted_fields(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=830001,
        form_id=900002,  # реальный allowlisted form_id (config/field_allowlist.yaml)
        normalized_payload={
            "fields": [
                {"id": 1, "name": "Проблема", "value": "Уникальный текст индексации 830001"},
                {"id": 3, "name": "Файлы", "value": "секретное_имя_файла.pdf"},
            ]
        },
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=False,
    )
    db_session.add(task)
    db_session.commit()

    search_index.reindex_task(db_session, task)

    doc = db_session.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.task_id == task.id)
    ).scalar_one()
    assert "Уникальный текст индексации 830001" in doc.text_content
    # Поле "Файлы" (id=3) явно исключено из allowlist формы 900002 — не должно попасть в индекс.
    assert "секретное_имя_файла.pdf" not in doc.text_content
    assert doc.has_analysis is False


def test_reindex_task_without_allowlist_indexes_metadata_only(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=830002,
        form_id=1,  # форма без записи в field_allowlist.yaml
        normalized_payload={"fields": [{"id": 1, "name": "x", "value": "не должно попасть в индекс"}]},
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=False,
    )
    db_session.add(task)
    db_session.commit()

    search_index.reindex_task(db_session, task)

    doc = db_session.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.task_id == task.id)
    ).scalar_one()
    assert doc.text_content == ""
    assert doc.pyrus_task_id == 830002


def test_reindex_task_includes_ai_summary_only_for_non_stale_result(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=830003,
        form_id=900002,
        normalized_payload={"fields": []},
        first_seen_at=now,
        last_seen_at=now,
        last_modified_date=now,
        is_archived=False,
    )
    db_session.add(task)
    db_session.flush()

    profile = AnalysisProfile(
        code="idx-test-profile",
        name="idx test",
        version=1,
        system_prompt="x",
        schema_json={},
        bulk_model="test-bulk-model",
        escalation_model="test-escalation-model",
    )
    db_session.add(profile)
    db_session.flush()

    job = AnalysisJob(
        task_id=task.id, profile_id=profile.id, last_modified_date=now, profile_version=1, status="succeeded"
    )
    db_session.add(job)
    db_session.flush()

    result = AnalysisResult(
        job_id=job.id,
        task_id=task.id,
        schema_version="1.0",
        result_json={"summary": "уникальное summary индекса 830003"},
        confidence=0.9,
        model="test-bulk-model",
        is_stale=False,
        created_at=now,
    )
    db_session.add(result)
    db_session.commit()

    search_index.reindex_task(db_session, task)

    doc = db_session.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.task_id == task.id)
    ).scalar_one()
    assert "уникальное summary индекса 830003" in doc.text_content
    assert doc.has_analysis is True
    assert doc.analysis_is_stale is False


def test_reindex_task_detects_stale_result_when_task_modified_after_analysis(
    db_session: Session,
) -> None:
    earlier = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(days=1)
    now = datetime.datetime.now(tz=datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=830004,
        form_id=900002,
        normalized_payload={"fields": []},
        first_seen_at=earlier,
        last_seen_at=now,
        last_modified_date=now,  # задача изменена ПОСЛЕ анализа
        is_archived=False,
    )
    db_session.add(task)
    db_session.flush()

    profile = AnalysisProfile(
        code="idx-stale-profile",
        name="idx stale",
        version=1,
        system_prompt="x",
        schema_json={},
        bulk_model="test-bulk-model",
        escalation_model="test-escalation-model",
    )
    db_session.add(profile)
    db_session.flush()

    job = AnalysisJob(
        task_id=task.id, profile_id=profile.id, last_modified_date=earlier, profile_version=1, status="succeeded"
    )
    db_session.add(job)
    db_session.flush()

    result = AnalysisResult(
        job_id=job.id,
        task_id=task.id,
        schema_version="1.0",
        result_json={"summary": "старый результат"},
        confidence=0.9,
        model="test-bulk-model",
        is_stale=False,
        created_at=earlier,
    )
    db_session.add(result)
    db_session.commit()

    search_index.reindex_task(db_session, task)

    doc = db_session.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.task_id == task.id)
    ).scalar_one()
    assert doc.analysis_is_stale is True


def test_reindex_all_updates_all_matching_tasks(db_session: Session) -> None:
    now = datetime.datetime.now(tz=datetime.UTC)
    for i in range(3):
        task = PyrusTask(
            pyrus_task_id=830100 + i,
            form_id=900002,
            normalized_payload={"fields": []},
            first_seen_at=now,
            last_seen_at=now,
            last_modified_date=now,
            is_archived=False,
        )
        db_session.add(task)
    db_session.commit()

    stats = search_index.reindex_all(db_session, task_id=830100)
    assert stats["tasks_indexed"] == 1

    docs = db_session.execute(
        select(TaskSearchDocument).where(TaskSearchDocument.pyrus_task_id.in_([830100, 830101, 830102]))
    ).scalars().all()
    assert len(docs) == 1
    assert docs[0].pyrus_task_id == 830100

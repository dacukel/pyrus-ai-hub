"""Приоритет свежих документов в очереди разбора.

Очередь выбиралась строго по возрастанию document.id. Пока в ней лежали
только текущие файлы, это был честный FIFO. После обнаружения 118 118
исторических версий (backfill по comments[].field_updates) тот же порядок
стал дефектом: новое вложение получает id больше всех исторических и
встаёт за ними — при темпе около 130 файлов в час это сотни часов
ожидания для счёта, приложенного сегодня.

Проверяются оба свойства сразу: свежий документ с БОЛЬШИМ id обязан быть
выбран раньше старого с меньшим, и при этом фоновая полоса обязана
продолжать разбирать историю, иначе получится голодание наоборот.
"""

import datetime
import uuid

from sqlalchemy.orm import Session

from app.db.enums import (
    DocumentPipelineStatus,
    DocumentSourceType,
    Sensitivity,
)
from app.db.models.document import Document
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services.documents.backlog import claim_discovered_documents


def _source(db: Session) -> PyrusSource:
    src = PyrusSource(
        source_type="FORM",
        pyrus_source_id=str(uuid.uuid4().int % 800_000_000 + 100_000_000),
        name="Тестовый источник приоритета",
        enabled=True,
        sensitivity=Sensitivity.INTERNAL,
        include_comments=True,
        detail_mode="full",
        allow_batch=True,
        chat_visible=False,
        writeback_allowed=False,
        config_json={},
    )
    db.add(src)
    db.flush()
    return src


def _task(db: Session, modified: datetime.datetime) -> PyrusTask:
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
        form_id=1,
        create_date=modified,
        last_modified_date=modified,
        normalized_payload={},
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    return task


def _doc(db: Session, src: PyrusSource, task: PyrusTask, name: str) -> Document:
    doc = Document(
        pyrus_file_id=str(uuid.uuid4().int % 800_000_000 + 100_000_000),
        filename=name,
        source_type=DocumentSourceType.TASK_FIELD,
        source_id=src.id,
        task_id=task.id,
        sensitivity=Sensitivity.INTERNAL,
        access_policy="business",
        download_status=DocumentPipelineStatus.DISCOVERED,
    )
    db.add(doc)
    db.flush()
    return doc


def test_fresh_document_is_claimed_before_old_historical_one(
    db_session: Session
) -> None:
    src = _source(db_session)
    old_task = _task(db_session, datetime.datetime(2024, 1, 10, tzinfo=datetime.UTC))
    fresh_task = _task(db_session, datetime.datetime.now(datetime.UTC))

    # Историческая версия создаётся ПЕРВОЙ, поэтому её id МЕНЬШЕ — именно
    # так выглядит очередь после backfill.
    historical = _doc(db_session, src, old_task, "историческая_версия.pdf")
    fresh = _doc(db_session, src, fresh_task, "свежий_счёт.pdf")
    assert historical.id < fresh.id, "предпосылка теста нарушена"

    claimed = claim_discovered_documents(db_session, limit=1, source_id=src.id)
    assert [d.id for d in claimed] == [fresh.id], (
        "выбран документ по возрастанию id — свежее вложение снова ждёт "
        "за историческим пластом"
    )


def test_background_lane_still_drains_history(db_session: Session) -> None:
    """Приоритет свежих не должен превращаться в голодание истории."""
    src = _source(db_session)
    old_task = _task(db_session, datetime.datetime(2024, 1, 10, tzinfo=datetime.UTC))
    fresh_task = _task(db_session, datetime.datetime.now(datetime.UTC))

    historical = [
        _doc(db_session, src, old_task, f"история_{i}.pdf") for i in range(4)
    ]
    fresh = [_doc(db_session, src, fresh_task, f"свежий_{i}.pdf") for i in range(4)]

    claimed = claim_discovered_documents(db_session, limit=4, source_id=src.id)
    ids = {d.id for d in claimed}
    assert ids & {d.id for d in fresh}, "свежие документы не попали в выборку"
    assert ids & {d.id for d in historical}, (
        "исторические документы не попали ни в одну выборку — фоновая "
        "полоса не работает, история не разберётся никогда"
    )


def test_claim_marks_documents_queued_and_does_not_double_issue(
    db_session: Session
) -> None:
    """Повторная выборка не выдаёт те же документы дважды."""
    src = _source(db_session)
    task = _task(db_session, datetime.datetime.now(datetime.UTC))
    docs = [_doc(db_session, src, task, f"файл_{i}.pdf") for i in range(3)]

    first = claim_discovered_documents(db_session, limit=2, source_id=src.id)
    second = claim_discovered_documents(db_session, limit=2, source_id=src.id)
    assert not ({d.id for d in first} & {d.id for d in second}), (
        "один документ выдан двум потребителям — дубли версий неизбежны"
    )
    assert len(first) + len(second) <= len(docs)
    for d in first:
        db_session.refresh(d)
        assert d.download_status == DocumentPipelineStatus.QUEUED

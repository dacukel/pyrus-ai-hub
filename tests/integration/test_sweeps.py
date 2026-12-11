"""Сквозные проходы с курсором.

Защищаемые свойства найдены на живых данных:

1. Инкрементальный обходчик берёт только задачи БЕЗ документов и только
   свежие, сортируя «сначала новые». Из-за этого задача 7000000001 с
   вложением «Заявка кассы.docx» пролежала месяцами и в Hub не попала, а
   файл, добавленный в задачу с уже известным вложением, не нашёлся бы
   никогда. Проход обязан пересматривать задачу независимо от того, есть
   ли у неё документы.

2. Курсор обязан двигаться и сохраняться между запусками, а дойдя до
   конца — начинать круг заново. Без этого хвост очереди не обрабатывается
   никогда.

3. Сбой на одной задаче не должен останавливать проход: иначе одна битая
   запись навсегда блокирует курсор и всё, что за ним.
"""

import datetime
import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services import sweeps


def _source(db: Session) -> PyrusSource:
    return db.execute(
        PyrusSource.__table__.select()
        .where(PyrusSource.__table__.c.source_type == "FORM")
        .limit(1)
    ).mappings().first()


def _task_with_file(db: Session, file_id: int, *, extra_file: int | None = None
                    ) -> PyrusTask:
    src_row = _source(db)
    src = db.get(PyrusSource, src_row["id"])
    values = [{"id": file_id, "name": "первый.pdf", "size": 100, "version": 1}]
    if extra_file:
        values.append(
            {"id": extra_file, "name": "второй.pdf", "size": 200, "version": 1}
        )
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
        form_id=int(src.pyrus_source_id) if str(src.pyrus_source_id).isdigit() else 1,
        create_date=now,
        normalized_payload={
            "id": 1,
            "fields": [{"id": 7, "name": "Файлы", "type": "file", "value": values}],
        },
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    db.add(PyrusTaskSource(task_id=task.id, source_id=src.id))
    db.flush()
    return task


def _set_cursor(db: Session, name: str, position: int) -> None:
    db.execute(
        text(
            "INSERT INTO sweep_cursors (name, position) VALUES (:n, :p) "
            "ON CONFLICT (name) DO UPDATE SET position = EXCLUDED.position"
        ),
        {"n": name, "p": position},
    )
    db.flush()


def test_cursor_advances_and_persists(db_session: Session) -> None:
    _set_cursor(db_session, sweeps.DOCUMENTS_SWEEP, 0)
    before = sweeps.get_cursor(db_session, sweeps.DOCUMENTS_SWEEP)
    result = sweeps.sweep_documents(db_session, limit=5)
    after = sweeps.get_cursor(db_session, sweeps.DOCUMENTS_SWEEP)
    assert after > before, "курсор не сдвинулся — хвост очереди не будет обработан"
    assert result["cursor"] == after


def test_cursor_wraps_around_at_the_end(db_session: Session) -> None:
    """Дойдя до конца, проход обязан начать круг заново."""
    _set_cursor(db_session, sweeps.DOCUMENTS_SWEEP, 2_000_000_000)
    result = sweeps.sweep_documents(db_session, limit=3)
    assert result["cycled"] is True
    assert sweeps.get_cursor(db_session, sweeps.DOCUMENTS_SWEEP) < 2_000_000_000


def test_task_with_existing_documents_is_rescanned(db_session: Session) -> None:
    """Главное отличие от инкрементального обходчика.

    Тот берёт только задачи БЕЗ документов, поэтому файл, добавленный
    позже в задачу с уже известным вложением, не находится никогда.
    """
    base = uuid.uuid4().int % 700_000_000 + 200_000_000
    first, second = base, base + 1
    task = _task_with_file(db_session, first)

    src = db_session.get(PyrusSource, _source(db_session)["id"])
    from app.services.documents.discovery_sync import sync_documents_for_task

    assert sync_documents_for_task(db_session, task, src) == 1
    db_session.flush()

    # В задачу добавили второй файл — payload обновился.
    payload = dict(task.normalized_payload)
    payload["fields"][0]["value"].append(
        {"id": second, "name": "второй.pdf", "size": 200, "version": 1}
    )
    task.normalized_payload = payload
    db_session.flush()

    _set_cursor(db_session, sweeps.DOCUMENTS_SWEEP, task.id - 1)
    result = sweeps.sweep_documents(db_session, limit=1)
    assert result["created"] >= 1, "проход не пересмотрел задачу с документами"

    rows = db_session.execute(
        text("SELECT pyrus_file_id FROM documents WHERE task_id = :t"),
        {"t": task.id},
    ).scalars().all()
    assert {str(first), str(second)} <= set(rows)


def test_one_broken_task_does_not_stop_the_sweep(db_session: Session) -> None:
    """Битая запись не должна навсегда блокировать курсор."""
    now = datetime.datetime.now(datetime.UTC)
    broken = PyrusTask(
        pyrus_task_id=uuid.uuid4().int % 800_000_000 + 100_000_000,
        form_id=1,
        create_date=now,
        normalized_payload={"fields": "это не список"},
        first_seen_at=now,
        last_seen_at=now,
    )
    db_session.add(broken)
    db_session.flush()

    _set_cursor(db_session, sweeps.DOCUMENTS_SWEEP, broken.id - 1)
    result = sweeps.sweep_documents(db_session, limit=2)
    assert sweeps.get_cursor(db_session, sweeps.DOCUMENTS_SWEEP) >= broken.id, (
        "курсор застрял на битой задаче"
    )
    assert result["failed"] >= 0


def test_history_sweep_accumulates_events_and_snapshots(db_session: Session) -> None:
    _set_cursor(db_session, sweeps.HISTORY_SWEEP, 0)
    first = sweeps.sweep_history(db_session, limit=20)
    assert first["scanned"] + first["skipped_no_raw_payload"] > 0
    assert sweeps.get_cursor(db_session, sweeps.HISTORY_SWEEP) > 0


def test_history_sweep_is_idempotent(db_session: Session) -> None:
    """Повторный проход по тем же задачам не плодит событий."""
    _set_cursor(db_session, sweeps.HISTORY_SWEEP, 0)
    first = sweeps.sweep_history(db_session, limit=15)
    _set_cursor(db_session, sweeps.HISTORY_SWEEP, 0)
    second = sweeps.sweep_history(db_session, limit=15)
    assert second["events"] == 0, (
        f"повторный проход создал {second['events']} событий заново "
        f"(первый — {first['events']})"
    )


def test_sweep_status_reports_remaining_work(db_session: Session) -> None:
    status = sweeps.sweep_status(db_session)
    assert status["tasks_total"] > 0
    names = {s["name"] for s in status["sweeps"]}
    assert sweeps.DOCUMENTS_SWEEP in names or sweeps.HISTORY_SWEEP in names
    for s in status["sweeps"]:
        assert "tasks_remaining_in_cycle" in s
        assert "full_cycles_done" in s


def test_coverage_reports_the_whole_funnel(db_session: Session) -> None:
    cov = sweeps.pipeline_coverage(db_session)
    docs = cov["documents"]
    for key in (
        "discovered", "downloaded", "av_passed", "processed", "indexed_fragments",
        "pending", "failed_download", "failed_extract", "unsupported",
        "coverage_percent", "oldest_pending_at", "throughput_per_hour",
        "backlog_eta_hours", "pending_by_sensitivity",
    ):
        assert key in docs, f"в воронке нет {key}"
    assert docs["discovered"] >= docs["downloaded"] >= 0
    assert "version_chains" in cov["file_versions"]
    assert "blocked_by_pyrus_permissions" in cov["sources"]
    assert "tasks_with_accumulated_history" in cov["history"]
    assert cov["limitations"], "ограничения обязаны быть названы явно"


def test_coverage_reports_whether_files_are_actually_reachable(
    db_session: Session
) -> None:
    """Дефект тома случался дважды и оба раза выглядел исправным снаружи.

    Контейнер healthy, запись в БД есть, инструмент отвечает — и только
    попытка выдать файл показывала, что тома нет. Поэтому показатели
    полноты обязаны отвечать и на вопрос «вижу ли я сами файлы».
    """
    cov = sweeps.pipeline_coverage(db_session)
    st = cov["document_storage"]
    assert "checked" in st
    if st["checked"]:
        assert "readable" in st and "detail" in st
        assert isinstance(st["readable"], bool)

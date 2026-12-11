"""Этап G3, раздел G3B-7: канонический фактический статус задачи Pyrus.

Источник истины — реальные поля Pyrus (is_closed/close_date/due), НЕ
результат AI-анализа (тот хранится отдельно в TaskSearchDocument.status из
AnalysisResult и отражает семантическую оценку, а не факт открытости).

pyrus_overdue сознательно НЕ хранится как колонка — "просрочено" зависит от
текущего момента времени, а не только от данных задачи, и статичное поле
рассинхронизировалось бы без отдельного события пересчёта. Вычисляется на
чтении.
"""

import dataclasses
import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.task import PyrusTask, PyrusTaskVersion
from app.services import crypto

BusinessStatus = Literal["open", "overdue", "closed", "unknown"]


@dataclasses.dataclass
class TaskFactualStatus:
    pyrus_is_closed: bool
    pyrus_is_archived: bool
    pyrus_current_step: int | None
    pyrus_due_date: datetime.datetime | None
    pyrus_close_date: datetime.datetime | None
    pyrus_overdue: bool
    business_status: BusinessStatus


def compute_task_status(
    task: PyrusTask, *, now: datetime.datetime | None = None
) -> TaskFactualStatus:
    now = now or datetime.datetime.now(tz=datetime.UTC)
    is_closed = task.is_archived  # см. app/db/models/task.py — синоним is_closed
    overdue = bool(
        task.due_date is not None and not is_closed and task.due_date < now
    )
    if is_closed:
        business_status: BusinessStatus = "closed"
    elif overdue:
        business_status = "overdue"
    else:
        business_status = "open"

    return TaskFactualStatus(
        pyrus_is_closed=is_closed,
        pyrus_is_archived=is_closed,
        pyrus_current_step=task.current_step,
        pyrus_due_date=task.due_date,
        pyrus_close_date=task.close_date,
        pyrus_overdue=overdue,
        business_status=business_status,
    )


def was_reopened(db: Session, task_id: int) -> bool:
    """Раздел G3B-7: "reopened" не существует как явный флаг Pyrus — но его
    можно достоверно определить по истории версий: is_closed=True в одной
    версии, за которой следует более поздняя версия с is_closed=False.
    Определяется только там, где структура normalized_payload это позволяет
    (redacted-хранилище сохраняет is_closed — см. sensitive_storage.py)."""
    versions = db.execute(
        select(PyrusTaskVersion)
        .where(PyrusTaskVersion.task_id == task_id)
        .order_by(PyrusTaskVersion.last_modified_date)
    ).scalars().all()

    was_closed_before = False
    for version in versions:
        payload = version.normalized_payload or {}
        is_closed = bool(payload.get("is_closed", False))
        if not is_closed and was_closed_before:
            return True
        was_closed_before = was_closed_before or is_closed
    return False


def _parse_dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclasses.dataclass
class BackfillResult:
    tasks_scanned: int = 0
    tasks_updated: int = 0
    tasks_unchanged: int = 0
    tasks_decrypt_failed: int = 0
    last_task_id: int | None = None


def backfill_task_status_batch(
    db: Session, *, after_task_id: int, batch_size: int, dry_run: bool, settings: Settings
) -> BackfillResult:
    """Раздел G3B-7: заполняет close_date/due_date для уже синхронизированных
    задач (найден баг — close_date всегда записывался как None). Для
    зашифрованных (confidential+) задач источник данных — расшифровка
    encrypted_raw_payload; для остальных — normalized_payload напрямую (там
    уже полный сырой payload)."""
    tasks = db.execute(
        select(PyrusTask)
        .where(PyrusTask.id > after_task_id)
        .order_by(PyrusTask.id)
        .limit(batch_size)
    ).scalars().all()

    result = BackfillResult(tasks_scanned=len(tasks))
    for task in tasks:
        result.last_task_id = task.id
        if task.encrypted_raw_payload is not None:
            try:
                source_payload = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
            except crypto.EncryptionKeyError:
                result.tasks_decrypt_failed += 1
                continue
        else:
            source_payload = task.normalized_payload or {}

        new_close = _parse_dt(source_payload.get("close_date"))
        new_due = _parse_dt(source_payload.get("due"))
        if new_close == task.close_date and new_due == task.due_date:
            result.tasks_unchanged += 1
            continue

        if not dry_run:
            task.close_date = new_close
            task.due_date = new_due
        result.tasks_updated += 1

    if not dry_run:
        db.commit()
    return result


def backfill_task_status_fully(
    db: Session, *, batch_size: int, dry_run: bool, settings: Settings
) -> BackfillResult:
    total = BackfillResult()
    after_id = 0
    while True:
        batch = backfill_task_status_batch(
            db, after_task_id=after_id, batch_size=batch_size, dry_run=dry_run, settings=settings
        )
        total.tasks_scanned += batch.tasks_scanned
        total.tasks_updated += batch.tasks_updated
        total.tasks_unchanged += batch.tasks_unchanged
        total.tasks_decrypt_failed += batch.tasks_decrypt_failed
        if batch.last_task_id is not None:
            total.last_task_id = batch.last_task_id
        if batch.tasks_scanned == 0 or batch.last_task_id is None:
            break
        after_id = batch.last_task_id
        if batch.tasks_scanned < batch_size:
            break
    return total

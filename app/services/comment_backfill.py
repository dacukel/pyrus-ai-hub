"""GATE C, раздел 5: backfill event_detail для уже синхронизированных
pyrus_comments. approval_choice/reassigned_to раньше использовались
ТОЛЬКО для classify_comment_event_type (какой это тип события) — само
значение никуда не сохранялось, поэтому approved/rejected/returned были
неотличимы друг от друга (все — просто "approval"), а "кому переназначена
задача" терялось совсем. Тот же decrypt-or-fallback паттерн, что уже
используется в app/services/task_status.py и app/services/canonical/
extraction.py (не консолидируется в общую функцию — раздел 13:
минимальное изменение, не трогаем уже проверенный код смежных backfill).

Батчируется по TASK (не по comment) — расшифровка/чтение normalized_payload
делается один раз на задачу, а не на каждый комментарий."""

import dataclasses

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.task import PyrusComment, PyrusTask
from app.services import crypto, normalization


@dataclasses.dataclass
class CommentBackfillResult:
    tasks_scanned: int = 0
    comments_updated: int = 0
    tasks_decrypt_failed: int = 0
    last_task_id: int | None = None


def _task_ids_needing_backfill(
    db: Session, *, after_task_id: int, batch_size: int, only_task_ids: set[int] | None = None
) -> list[int]:
    """Только задачи, у которых есть хотя бы один approval/reassignment
    комментарий без event_detail — не трогаем задачи без таких событий.
    only_task_ids — точечное ограничение (используется тестами для
    изоляции от реальных production-данных под тем же db_session; та же
    причина, что monkeypatch sources_for_tier в test_tier_sync_task.py)."""
    query = select(PyrusComment.task_id).where(
        PyrusComment.task_id > after_task_id,
        PyrusComment.event_type.in_(("approval", "reassignment")),
        PyrusComment.event_detail.is_(None),
    )
    if only_task_ids is not None:
        query = query.where(PyrusComment.task_id.in_(only_task_ids))
    rows = db.execute(query.distinct().order_by(PyrusComment.task_id).limit(batch_size)).scalars().all()
    return list(rows)


def backfill_comment_event_detail_batch(
    db: Session, *, after_task_id: int, batch_size: int, dry_run: bool, settings: Settings,
    only_task_ids: set[int] | None = None,
) -> CommentBackfillResult:
    task_ids = _task_ids_needing_backfill(
        db, after_task_id=after_task_id, batch_size=batch_size, only_task_ids=only_task_ids
    )
    result = CommentBackfillResult(tasks_scanned=len(task_ids))
    for task_id in task_ids:
        result.last_task_id = task_id
        task = db.get(PyrusTask, task_id)
        if task is None:
            continue
        if task.encrypted_raw_payload is not None:
            try:
                payload = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
            except crypto.EncryptionKeyError:
                result.tasks_decrypt_failed += 1
                continue
        else:
            payload = task.normalized_payload or {}

        raw_comments = payload.get("comments") or []
        by_comment_id = {
            normalization.resolve_comment_id(task.pyrus_task_id, c): c
            for c in raw_comments if isinstance(c, dict)
        }

        rows = db.execute(
            select(PyrusComment).where(
                PyrusComment.task_id == task_id,
                PyrusComment.event_type.in_(("approval", "reassignment")),
                PyrusComment.event_detail.is_(None),
            )
        ).scalars().all()
        for row in rows:
            raw_comment = by_comment_id.get(row.pyrus_comment_id)
            if raw_comment is None:
                continue
            detail = normalization.extract_comment_event_detail(raw_comment)
            if detail is None:
                continue
            if not dry_run:
                row.event_detail = detail
            result.comments_updated += 1
    if not dry_run:
        db.commit()
    return result


def backfill_comment_event_detail_fully(
    db: Session, *, batch_size: int, dry_run: bool, settings: Settings,
    only_task_ids: set[int] | None = None,
) -> CommentBackfillResult:
    total = CommentBackfillResult()
    after_id = 0
    while True:
        batch = backfill_comment_event_detail_batch(
            db, after_task_id=after_id, batch_size=batch_size, dry_run=dry_run, settings=settings,
            only_task_ids=only_task_ids,
        )
        total.tasks_scanned += batch.tasks_scanned
        total.comments_updated += batch.comments_updated
        total.tasks_decrypt_failed += batch.tasks_decrypt_failed
        if batch.last_task_id is not None:
            total.last_task_id = batch.last_task_id
        if batch.tasks_scanned == 0 or batch.last_task_id is None:
            break
        after_id = batch.last_task_id
        if batch.tasks_scanned < batch_size:
            break
    return total


# GATE D.2, раздел 7: живым тестом (задача 7000000001) подтверждено, что
# comment/system_event иногда МАСКИРУЮТ реальное структурное событие —
# comment.py::classify_comment_event_type изменена (2026-08-26), чтобы
# новые sync'и классифицировали их верно, но уже засинхронизированные
# строки (event_type='comment'/'system_event' с event_type НЕВЕРНЫМ) сами
# по себе не переклассифицируются — этот backfill дополнительно правит
# САМ event_type (не только event_detail, в отличие от backfill выше, где
# event_type изначально был верным)."""
def _task_ids_needing_event_type_backfill(
    db: Session, *, after_task_id: int, batch_size: int, only_task_ids: set[int] | None = None
) -> list[int]:
    query = select(PyrusComment.task_id).where(
        PyrusComment.task_id > after_task_id,
        PyrusComment.event_type.in_(("comment", "system_event")),
    )
    if only_task_ids is not None:
        query = query.where(PyrusComment.task_id.in_(only_task_ids))
    rows = db.execute(query.distinct().order_by(PyrusComment.task_id).limit(batch_size)).scalars().all()
    return list(rows)


def backfill_comment_event_type_batch(
    db: Session, *, after_task_id: int, batch_size: int, dry_run: bool, settings: Settings,
    only_task_ids: set[int] | None = None,
) -> CommentBackfillResult:
    task_ids = _task_ids_needing_event_type_backfill(
        db, after_task_id=after_task_id, batch_size=batch_size, only_task_ids=only_task_ids
    )
    result = CommentBackfillResult(tasks_scanned=len(task_ids))
    for task_id in task_ids:
        result.last_task_id = task_id
        task = db.get(PyrusTask, task_id)
        if task is None:
            continue
        if task.encrypted_raw_payload is not None:
            try:
                payload = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
            except crypto.EncryptionKeyError:
                result.tasks_decrypt_failed += 1
                continue
        else:
            payload = task.normalized_payload or {}

        raw_comments = payload.get("comments") or []
        by_comment_id = {
            normalization.resolve_comment_id(task.pyrus_task_id, c): c
            for c in raw_comments if isinstance(c, dict)
        }

        rows = db.execute(
            select(PyrusComment).where(
                PyrusComment.task_id == task_id,
                PyrusComment.event_type.in_(("comment", "system_event")),
            )
        ).scalars().all()
        for row in rows:
            raw_comment = by_comment_id.get(row.pyrus_comment_id)
            if raw_comment is None:
                continue
            new_event_type = normalization.classify_comment_event_type(raw_comment)
            if new_event_type == row.event_type:
                continue
            if not dry_run:
                row.event_type = new_event_type
                row.event_detail = normalization.extract_comment_event_detail(raw_comment)
            result.comments_updated += 1
    if not dry_run:
        db.commit()
    return result


def backfill_comment_event_type_fully(
    db: Session, *, batch_size: int, dry_run: bool, settings: Settings,
    only_task_ids: set[int] | None = None,
) -> CommentBackfillResult:
    total = CommentBackfillResult()
    after_id = 0
    while True:
        batch = backfill_comment_event_type_batch(
            db, after_task_id=after_id, batch_size=batch_size, dry_run=dry_run, settings=settings,
            only_task_ids=only_task_ids,
        )
        total.tasks_scanned += batch.tasks_scanned
        total.comments_updated += batch.comments_updated
        total.tasks_decrypt_failed += batch.tasks_decrypt_failed
        if batch.last_task_id is not None:
            total.last_task_id = batch.last_task_id
        if batch.tasks_scanned == 0 or batch.last_task_id is None:
            break
        after_id = batch.last_task_id
        if batch.tasks_scanned < batch_size:
            break
    return total

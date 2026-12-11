"""Движок исторической и инкрементальной синхронизации формы Pyrus -> PostgreSQL.

Общий движок для historical и incremental: оба режима отличаются только тем,
как вычисляется (window_start, window_end) и как используется watermark
(см. app/services/sync/incremental.py). Сама пагинация/UPSERT/checkpoint —
общие. Контракт register подтверждён live-тестом Этапа B —
см. docs/SYNC_DESIGN.md.
"""

import asyncio
import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    AppError,
    PyrusAccessDeniedError,
    PyrusNotFoundError,
    PyrusTemporaryError,
    PyrusValidationError,
)
from app.core.logging import get_logger
from app.core.metrics import (
    SYNC_ERRORS_TOTAL,
    SYNC_PAGINATION_NO_PROGRESS_TOTAL,
    SYNC_RUN_DURATION_SECONDS,
    SYNC_RUNS_TOTAL,
    SYNC_TASKS_CREATED_TOTAL,
    SYNC_TASKS_RECEIVED_TOTAL,
    SYNC_TASKS_SKIPPED_TOTAL,
    SYNC_TASKS_UPDATED_TOTAL,
)
from app.db.enums import Completeness, SourceType, SyncStatus, SyncType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun
from app.db.models.task import PyrusComment, PyrusTask, PyrusTaskSource, PyrusTaskVersion
from app.services import crypto, normalization, sensitive_storage
from app.services.sync.lock import SourceLockedError, SyncSourceLock
from app.services.sync.pagination import PaginationNoProgressError, process_page

logger = get_logger(__name__)

# Ошибки на уровне одной задачи — не должны обрушивать весь run (см. SYNC_DESIGN.md).
_PER_TASK_RECOVERABLE = (
    PyrusNotFoundError,
    PyrusAccessDeniedError,
    PyrusTemporaryError,
    PyrusValidationError,
)


class UnresolvableSourceError(AppError):
    """Источник для sync не найден, не является формой или недоступен."""


class UnsafeStorageError(AppError):
    """Раздел 4 Этапа G3: confidential/restricted/highly_restricted источник
    нельзя синхронизировать, пока не настроен ключ шифрования — жёсткая
    защита от случайной записи сырого чувствительного payload в plaintext."""


def _parse_pyrus_datetime(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _format_pyrus_datetime(value: datetime.datetime) -> str:
    return value.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_historical_run(
    db: Session,
    source_id: int,
    *,
    window_start: datetime.datetime | None,
    window_end: datetime.datetime | None,
    page_size: int,
    include_archived: bool,
    max_tasks: int | None = None,
) -> SyncRun:
    source = db.get(PyrusSource, source_id)
    if source is None or source.source_type != SourceType.FORM:
        raise UnresolvableSourceError(
            f"Источник id={source_id} не найден или не является формой"
        )

    now = datetime.datetime.now(tz=datetime.UTC)
    run = SyncRun(
        source_id=source_id,
        sync_type=SyncType.HISTORICAL,
        window_start=window_start,
        window_end=window_end or now,
        cursor_last_id=None,
        page_size=page_size,
        include_archived=include_archived,
        max_tasks=max_tasks,
        status=SyncStatus.RUNNING,
        completeness=Completeness.UNKNOWN,
        started_at=now,
    )
    db.add(run)
    db.add(
        AuditLog(
            actor="system",
            action="sync_started",
            entity_type="sync_run",
            entity_id=None,
            details_json={"sync_type": "historical", "source_id": source_id},
            created_at=now,
        )
    )
    db.commit()
    db.refresh(run)
    return run


async def _fetch_details_concurrently(
    client: PyrusClient, pyrus_task_ids: list[int], max_concurrency: int
) -> dict[int, dict[str, Any] | Exception]:
    semaphore = asyncio.Semaphore(max(1, max_concurrency))
    results: dict[int, dict[str, Any] | Exception] = {}

    async def _fetch_one(task_id: int) -> None:
        async with semaphore:
            try:
                results[task_id] = await client.get_task(task_id)
            except _PER_TASK_RECOVERABLE as exc:
                results[task_id] = exc

    await asyncio.gather(*(_fetch_one(tid) for tid in pyrus_task_ids))
    return results


def _needs_detail_fetch(existing: PyrusTask | None, register_entry: dict[str, Any]) -> bool:
    if existing is None:
        return True
    register_modified = _parse_pyrus_datetime(register_entry.get("last_modified_date"))
    return existing.last_modified_date != register_modified


def _apply_task_detail(
    db: Session,
    source: PyrusSource,
    pyrus_task_id: int,
    detail_response: dict[str, Any],
    now: datetime.datetime,
    settings: Settings,
) -> tuple[PyrusTask, bool, bool]:
    """UPSERT задачи + версия при изменении content_hash. Возвращает (task, created, version_created).

    Раздел 4 Этапа G3: для confidential/restricted/highly_restricted источников
    сырой payload (значения полей формы) уходит ТОЛЬКО в зашифрованный
    encrypted_raw_payload; normalized_payload хранит редактированную
    структуру без значений (app/services/sensitive_storage.py). content_hash
    считается по ПОЛНОМУ payload — иначе изменение значения чувствительного
    поля не создавало бы новую версию.
    """
    full_task = normalization.extract_task(detail_response)
    content_hash = normalization.compute_task_content_hash(full_task)
    last_modified = _parse_pyrus_datetime(full_task.get("last_modified_date"))
    create_date = _parse_pyrus_datetime(full_task.get("create_date"))
    is_closed = bool(full_task.get("is_closed", False))
    # Раздел G3B-7: раньше close_date жёстко записывался как None даже для
    # закрытых задач — реальный баг, найден при подготовке канонического
    # статуса. due — единственное поле дедлайна на верхнем уровне Pyrus
    # task detail (подтверждено live-тестом, ключ "due", не "due_date").
    close_date = _parse_pyrus_datetime(full_task.get("close_date"))
    due_date = _parse_pyrus_datetime(full_task.get("due"))

    needs_safe_storage = sensitive_storage.requires_safe_storage(source.sensitivity)
    if needs_safe_storage and not crypto.encryption_configured(settings):
        raise UnsafeStorageError(
            f"Источник id={source.id} ({source.sensitivity.value}) требует "
            "безопасного хранения, но raw_payload_encryption_key не настроен"
        )
    if needs_safe_storage:
        stored_payload = sensitive_storage.redact_task_for_plaintext_storage(full_task)
        encrypted_blob: bytes | None = crypto.encrypt_payload(full_task, settings)
    else:
        stored_payload = full_task
        encrypted_blob = None

    comments = full_task.get("comments", [])

    existing = db.execute(
        select(PyrusTask).where(PyrusTask.pyrus_task_id == pyrus_task_id)
    ).scalar_one_or_none()

    if existing is None:
        task = PyrusTask(
            pyrus_task_id=pyrus_task_id,
            form_id=full_task.get("form_id"),
            create_date=create_date,
            last_modified_date=last_modified,
            close_date=close_date,
            due_date=due_date,
            current_step=full_task.get("current_step"),
            author_id=_author_id(full_task),
            author_name=_author_name(full_task),
            normalized_payload=stored_payload,
            encrypted_raw_payload=encrypted_blob,
            content_hash=content_hash,
            first_seen_at=now,
            last_seen_at=now,
            is_archived=is_closed,
        )
        db.add(task)
        db.flush()
        db.add(
            PyrusTaskVersion(
                task_id=task.id,
                last_modified_date=last_modified or now,
                content_hash=content_hash,
                normalized_payload=stored_payload,
                created_at=now,
            )
        )
        _sync_comments(
            db, task.id, pyrus_task_id, comments, now,
            storage_mode=sensitive_storage.comment_storage_mode(source.sensitivity),
            settings=settings,
        )
        return task, True, True

    version_created = existing.content_hash != content_hash
    existing.form_id = full_task.get("form_id")
    existing.create_date = existing.create_date or create_date
    existing.last_modified_date = last_modified
    existing.close_date = close_date
    existing.due_date = due_date
    existing.current_step = full_task.get("current_step")
    existing.author_id = _author_id(full_task) or existing.author_id
    existing.author_name = _author_name(full_task) or existing.author_name
    existing.normalized_payload = stored_payload
    existing.encrypted_raw_payload = encrypted_blob
    existing.content_hash = content_hash
    existing.last_seen_at = now
    existing.is_archived = is_closed
    if version_created:
        db.add(
            PyrusTaskVersion(
                task_id=existing.id,
                last_modified_date=last_modified or now,
                content_hash=content_hash,
                normalized_payload=stored_payload,
                created_at=now,
            )
        )
    _sync_comments(
        db, existing.id, pyrus_task_id, comments, now,
        storage_mode=sensitive_storage.comment_storage_mode(source.sensitivity),
        settings=settings,
    )
    return existing, False, version_created


def _sync_comments(
    db: Session,
    task_id: int,
    pyrus_task_id: int,
    comments: list[dict[str, Any]],
    now: datetime.datetime,
    *,
    storage_mode: sensitive_storage.CommentStorageMode,
    settings: Settings,
) -> int:
    """Раздел G3B-1.4: политика хранения текста комментария по sensitivity
    источника — см. app/services/sensitive_storage.py::comment_storage_mode."""
    created = 0
    for comment in comments:
        comment_id = normalization.resolve_comment_id(pyrus_task_id, comment)
        existing = db.execute(
            select(PyrusComment).where(
                PyrusComment.task_id == task_id,
                PyrusComment.pyrus_comment_id == comment_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            continue
        author = comment.get("author")
        text: str | None = None
        encrypted_text: bytes | None = None
        if storage_mode == "full":
            text = comment.get("text")
        elif storage_mode == "encrypted":
            raw_text = comment.get("text")
            if raw_text:
                encrypted_text = crypto.encrypt_payload({"text": raw_text}, settings)
        # storage_mode == "redacted": ни text, ни encrypted_text не заполняются.
        db.add(
            PyrusComment(
                pyrus_comment_id=comment_id,
                task_id=task_id,
                create_date=_parse_pyrus_datetime(comment.get("create_date")),
                author_ref=author if isinstance(author, dict) else {},
                event_type=normalization.classify_comment_event_type(comment),
                text_redacted=text,
                encrypted_text=encrypted_text,
                event_detail=normalization.extract_comment_event_detail(comment),
                content_hash=normalization.compute_comment_content_hash(
                    pyrus_task_id, comment
                ),
                created_at=now,
            )
        )
        created += 1
    return created


def _ensure_membership(db: Session, task_id: int, source_id: int) -> bool:
    existing = db.execute(
        select(PyrusTaskSource).where(
            PyrusTaskSource.task_id == task_id, PyrusTaskSource.source_id == source_id
        )
    ).scalar_one_or_none()
    if existing is not None:
        return False
    db.add(PyrusTaskSource(task_id=task_id, source_id=source_id))
    return True


async def execute_run(
    db: Session, run_id: int, settings: Settings | None = None, actor: str = "system"
) -> SyncRun:
    settings = settings or get_settings()
    run = db.get(SyncRun, run_id)
    if run is None:
        raise AppError(f"SyncRun id={run_id} не найден")

    source = db.get(PyrusSource, run.source_id)
    if source is None:
        raise UnresolvableSourceError(f"Источник id={run.source_id} не найден")

    # QUEUED/STALLED -> RUNNING: раздел G3B-5 — Celery worker реально начал
    # выполнение (см. --queue в app.cli.sync_cmd, app.tasks.sync_tasks).
    if run.status in (SyncStatus.QUEUED, SyncStatus.STALLED):
        is_resume = run.cursor_last_id is not None
        run.status = SyncStatus.RUNNING
        db.commit()
        if is_resume:
            _record_audit(db, actor, "sync_resumed", run)

    start_time = datetime.datetime.now(tz=datetime.UTC)
    total_processed = run.created_count + run.updated_count + run.skipped_count

    try:
        with SyncSourceLock(run.source_id, owner=str(run_id), settings=settings) as lock:
            async with PyrusClient(settings) as client:
                while True:
                    # Раздел G3B-5 Этапа G3: heartbeat на каждой странице —
                    # продлевает Redis-блокировку (иначе TTL=30мин истекал бы
                    # на длинных sync) и даёт watchdog'у сигнал "жив, просто
                    # медленно" вместо ложного STALLED на большом источнике.
                    lock.renew()
                    run.last_heartbeat_at = datetime.datetime.now(tz=datetime.UTC)
                    db.commit()
                    cursor = int(run.cursor_last_id) if run.cursor_last_id else None
                    window_start_str = (
                        _format_pyrus_datetime(run.window_start) if run.window_start else None
                    )
                    window_end_str = (
                        _format_pyrus_datetime(run.window_end) if run.window_end else None
                    )
                    # Historical: фильтр по дате создания (стабильное фиксированное окно).
                    # Incremental: фильтр по дате изменения (подтверждено live-тестом
                    # Этапа B как рабочий механизм для отслеживания изменений).
                    if run.sync_type == SyncType.INCREMENTAL:
                        date_kwargs = {
                            "modified_after": window_start_str,
                            "modified_before": window_end_str,
                        }
                    else:
                        date_kwargs = {
                            "created_after": window_start_str,
                            "created_before": window_end_str,
                        }
                    response = await client.get_form_register(
                        int(source.pyrus_source_id),
                        item_count=run.page_size,
                        include_archived=run.include_archived,
                        id_gt=cursor,
                        sort="id",
                        **date_kwargs,
                    )
                    raw_tasks = response.get("tasks", [])
                    SYNC_TASKS_RECEIVED_TOTAL.inc(len(raw_tasks))
                    run.received_count += len(raw_tasks)

                    try:
                        outcome = process_page(
                            raw_tasks, cursor_last_id=cursor, item_count=run.page_size
                        )
                    except PaginationNoProgressError as exc:
                        SYNC_PAGINATION_NO_PROGRESS_TOTAL.inc()
                        run.status = SyncStatus.FAILED
                        run.completeness = Completeness.UNKNOWN
                        run.error = f"pagination_no_progress: {exc}"
                        run.finished_at = datetime.datetime.now(tz=datetime.UTC)
                        db.commit()
                        _record_audit(db, actor, "sync_failed", run)
                        raise

                    stop_after_this_page = False
                    if outcome.new_tasks:
                        to_fetch: list[int] = []
                        for entry in outcome.new_tasks:
                            pyrus_task_id = int(entry["id"])
                            existing = db.execute(
                                select(PyrusTask).where(
                                    PyrusTask.pyrus_task_id == pyrus_task_id
                                )
                            ).scalar_one_or_none()
                            if _needs_detail_fetch(existing, entry):
                                to_fetch.append(pyrus_task_id)
                            else:
                                # _needs_detail_fetch вернул False только когда existing не None.
                                assert existing is not None  # noqa: S101
                                existing.last_seen_at = datetime.datetime.now(
                                    tz=datetime.UTC
                                )
                                _ensure_membership(db, existing.id, run.source_id)
                                run.skipped_count += 1
                                SYNC_TASKS_SKIPPED_TOTAL.inc()
                                total_processed += 1
                                if (
                                    run.max_tasks is not None
                                    and total_processed >= run.max_tasks
                                ):
                                    stop_after_this_page = True
                                    break

                        details = await _fetch_details_concurrently(
                            client, to_fetch, settings.pyrus_max_concurrency
                        )

                        now = datetime.datetime.now(tz=datetime.UTC)
                        for pyrus_task_id in to_fetch:
                            result = details[pyrus_task_id]
                            if isinstance(result, Exception):
                                run.error_count += 1
                                SYNC_ERRORS_TOTAL.inc()
                                logger.warning(
                                    "sync_task_detail_failed",
                                    run_id=run_id,
                                    error_type=type(result).__name__,
                                )
                                continue
                            task, created, _version_created = _apply_task_detail(
                                db, source, pyrus_task_id, result, now, settings
                            )
                            _ensure_membership(db, task.id, run.source_id)
                            if created:
                                run.created_count += 1
                                SYNC_TASKS_CREATED_TOTAL.inc()
                            else:
                                run.updated_count += 1
                                SYNC_TASKS_UPDATED_TOTAL.inc()
                            total_processed += 1

                            if run.max_tasks is not None and total_processed >= run.max_tasks:
                                stop_after_this_page = True
                                break

                    run.cursor_last_id = (
                        str(outcome.next_cursor) if outcome.next_cursor is not None else None
                    )
                    db.commit()

                    if stop_after_this_page:
                        run.status = SyncStatus.PARTIAL
                        run.completeness = Completeness.PARTIAL
                        run.finished_at = datetime.datetime.now(tz=datetime.UTC)
                        db.commit()
                        _record_audit(db, actor, "sync_partial", run)
                        break

                    if outcome.is_last_page and not outcome.new_tasks:
                        run.status = SyncStatus.SUCCESS
                        run.completeness = (
                            Completeness.COMPLETE
                            if run.error_count == 0
                            else Completeness.PARTIAL
                        )
                        run.finished_at = datetime.datetime.now(tz=datetime.UTC)
                        db.commit()
                        _record_audit(
                            db,
                            actor,
                            "sync_completed"
                            if run.completeness == Completeness.COMPLETE
                            else "sync_partial",
                            run,
                        )
                        break
    except Exception as exc:
        # Раздел G3B-5 Этапа G3: найдено живым инцидентом (Волна 4,
        # источники 43/82) — PyrusValidationError с error_code=too_many_requests
        # от get_form_register() (уровень страницы, не отдельной задачи —
        # не покрыт _PER_TASK_RECOVERABLE в _fetch_details_concurrently)
        # пробрасывался наружу необработанным, оставляя SyncRun в статусе
        # RUNNING навсегда (осиротевшая запись, обнаруживаемая только по
        # 10-минутному watchdog вместо немедленного FAILED). Идемпотентно:
        # если конкретный except выше (PaginationNoProgressError) уже
        # перевёл run в FAILED и вызвал raise, run.status здесь уже не
        # RUNNING/QUEUED — повторно не перезаписываем.
        if run.status in (SyncStatus.RUNNING, SyncStatus.QUEUED):
            run.status = SyncStatus.FAILED
            run.completeness = Completeness.UNKNOWN
            run.error = f"{type(exc).__name__}: {exc}"[:2000]
            run.finished_at = datetime.datetime.now(tz=datetime.UTC)
            db.commit()
            _record_audit(db, actor, "sync_failed", run)
        raise
    finally:
        duration = (datetime.datetime.now(tz=datetime.UTC) - start_time).total_seconds()
        SYNC_RUN_DURATION_SECONDS.labels(sync_type=run.sync_type.value).observe(duration)
        SYNC_RUNS_TOTAL.labels(
            sync_type=run.sync_type.value, status=run.status.value
        ).inc()

    return run


def _record_audit(db: Session, actor: str, action: str, run: SyncRun) -> None:
    db.add(
        AuditLog(
            actor=actor,
            action=action,
            entity_type="sync_run",
            entity_id=str(run.id),
            details_json={
                "status": run.status.value,
                "completeness": run.completeness.value,
                "received_count": run.received_count,
                "created_count": run.created_count,
                "updated_count": run.updated_count,
                "skipped_count": run.skipped_count,
                "error_count": run.error_count,
            },
            created_at=datetime.datetime.now(tz=datetime.UTC),
        )
    )
    db.commit()


__all__ = [
    "SourceLockedError",
    "UnresolvableSourceError",
    "create_historical_run",
    "execute_run",
]


# --- Автор задачи ------------------------------------------------------
#
# Берётся из ответа Pyrus (full_task), а не из stored_payload: у источников
# повышенной чувствительности stored_payload уже прошёл редакцию и author
# из него вырезан. Если бы колонки заполнялись из него, у 47 тысяч задач
# автор молча остался бы пустым — ровно та дыра, ради которой колонки и
# заводились.


def _author_id(full_task: dict) -> int | None:
    raw = (full_task.get("author") or {}).get("id")
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _author_name(full_task: dict) -> str | None:
    a = full_task.get("author") or {}
    name = f"{a.get('last_name', '') or ''} {a.get('first_name', '') or ''}".strip()
    return name or (a.get("email") or None)

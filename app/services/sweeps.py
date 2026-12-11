"""Сквозные проходы с курсором: документы и история изменений.

Зачем это отдельно от инкрементальных обходчиков. Инкрементальный обход
устроен как «возьми N самых свежих, у которых ещё ничего нет». У такой
выборки есть постоянная слепая зона:

* задача, у которой уже есть хотя бы один документ, больше не
  пересматривается — файл, добавленный позже, не найдут никогда;
* задача старше окна давности не попадает в выборку вообще;
* сортировка «сначала новые» с лимитом вытесняет старые задачи, пока
  приходят новые.

Причина отдельного sweep: старую задачу с уже известным документом может
изменить новое вложение, хотя сама задача больше не попадает в узкое окно
свежих записей.

Здесь обход идёт по возрастанию id, курсор помнит позицию, после конца
начинается новый круг. Задача гарантированно получает очередь за конечное
время, а сбой на одной задаче не валит проход.
"""

from __future__ import annotations

import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource

logger = get_logger(__name__)

DOCUMENTS_SWEEP = "documents"
HISTORY_SWEEP = "history"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def get_cursor(db: Session, name: str) -> int:
    row = db.execute(
        text("SELECT position FROM sweep_cursors WHERE name = :n"), {"n": name}
    ).scalar_one_or_none()
    return int(row or 0)


def _save_cursor(
    db: Session, name: str, position: int, *, batch: int, cycled: bool, result: str
) -> None:
    db.execute(
        text(
            """
            INSERT INTO sweep_cursors
                (name, position, cycles, last_batch_size, last_result, updated_at)
            VALUES (:n, :p, :c, :b, :r, :t)
            ON CONFLICT (name) DO UPDATE SET
                position = EXCLUDED.position,
                cycles = sweep_cursors.cycles + EXCLUDED.cycles,
                last_batch_size = EXCLUDED.last_batch_size,
                last_result = EXCLUDED.last_result,
                updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "n": name, "p": position, "c": 1 if cycled else 0,
            "b": batch, "r": result[:255], "t": _now(),
        },
    )


def _next_batch(db: Session, cursor: int, limit: int) -> list[PyrusTask]:
    return list(
        db.execute(
            select(PyrusTask)
            .where(PyrusTask.id > cursor)
            .order_by(PyrusTask.id)
            .limit(limit)
        ).scalars().all()
    )


def sweep_documents(
    db: Session, *, limit: int = 200, settings: Settings | None = None
) -> dict[str, Any]:
    """Один шаг сквозного обхода вложений.

    В отличие от инкрементального обходчика пересматривает задачу ДАЖЕ
    если документы у неё уже есть: именно так находятся файлы, добавленные
    или заменённые после первого обнаружения.
    """
    from app.services.documents import discovery_sync

    settings = settings or get_settings()
    cursor = get_cursor(db, DOCUMENTS_SWEEP)
    tasks = _next_batch(db, cursor, limit)
    cycled = False
    if not tasks:
        cursor, cycled = 0, True
        tasks = _next_batch(db, 0, limit)
    if not tasks:
        _save_cursor(db, DOCUMENTS_SWEEP, 0, batch=0, cycled=cycled, result="пусто")
        db.commit()
        return {"scanned": 0, "created": 0, "failed": 0, "cursor": 0, "cycled": cycled}

    created = scanned = failed = 0
    last_id = cursor
    for task in tasks:
        last_id = task.id
        try:
            source_id = db.execute(
                select(PyrusTaskSource.source_id)
                .where(PyrusTaskSource.task_id == task.id)
                .order_by(PyrusTaskSource.id)
                .limit(1)
            ).scalar_one_or_none()
            if source_id is None:
                continue
            source = db.get(PyrusSource, source_id)
            if source is None:
                continue
            created += discovery_sync.sync_documents_for_task(
                db, task, source, settings
            )
            scanned += 1
        except Exception:
            # Сбой одной задачи не должен останавливать проход: иначе одна
            # битая запись навсегда блокирует курсор и всё за ним.
            failed += 1
            db.rollback()
            logger.exception("sweep_documents_task_failed", task_id=task.id)

    _save_cursor(
        db, DOCUMENTS_SWEEP, last_id, batch=len(tasks), cycled=cycled,
        result=f"scanned={scanned} created={created} failed={failed}",
    )
    db.commit()
    return {
        "scanned": scanned, "created": created, "failed": failed,
        "cursor": last_id, "cycled": cycled,
    }


def sweep_history(
    db: Session, *, limit: int = 120, settings: Settings | None = None
) -> dict[str, Any]:
    """Один шаг накопления истории изменений.

    build_events_for_task и capture_snapshot существовали и работали, но
    вызывались только по запросу — поэтому события накопились лишь у тех
    задач, о которых кто-то спрашивал (1 061 из 61 759). Здесь они
    вызываются планово и по кругу.

    Снимок нужен ровно для того, чтобы у СЛЕДУЮЩЕГО изменения было с чем
    сравнивать: Pyrus прежнее значение не отдаёт, и без снимка старое
    значение навсегда остаётся UNKNOWN_PRIOR_VALUE.
    """
    from app.services.canonical import audit_trail

    settings = settings or get_settings()
    cursor = get_cursor(db, HISTORY_SWEEP)
    tasks = _next_batch(db, cursor, limit)
    cycled = False
    if not tasks:
        cursor, cycled = 0, True
        tasks = _next_batch(db, 0, limit)
    if not tasks:
        _save_cursor(db, HISTORY_SWEEP, 0, batch=0, cycled=cycled, result="пусто")
        db.commit()
        return {"scanned": 0, "events": 0, "snapshots": 0,
                "skipped_no_raw_payload": 0, "failed": 0,
                "cursor": 0, "cycled": cycled}

    events = snapshots = scanned = failed = skipped = 0
    last_id = cursor
    for task in tasks:
        last_id = task.id
        try:
            built = audit_trail.build_events_for_task(
                db, int(task.pyrus_task_id), commit=False
            )
            if built.get("error"):
                # Нет сырого payload — истории взяться неоткуда. Это не
                # сбой прохода, а честное ограничение конкретной задачи.
                skipped += 1
                continue
            events += int(built.get("events_created") or 0)
            snap = audit_trail.capture_snapshot(
                db, int(task.pyrus_task_id), commit=False
            )
            if snap.get("created"):
                snapshots += 1
            scanned += 1
        except Exception:
            failed += 1
            db.rollback()
            logger.exception("sweep_history_task_failed", task_id=task.id)

    _save_cursor(
        db, HISTORY_SWEEP, last_id, batch=len(tasks), cycled=cycled,
        result=f"scanned={scanned} events={events} snapshots={snapshots} "
             f"skipped={skipped} failed={failed}",
    )
    db.commit()
    return {
        "scanned": scanned, "events": events, "snapshots": snapshots,
        "skipped_no_raw_payload": skipped, "failed": failed,
        "cursor": last_id, "cycled": cycled,
    }


def sweep_status(db: Session) -> dict[str, Any]:
    """Где сейчас проходы и сколько осталось до полного круга."""
    total = db.execute(select(func.count(PyrusTask.id))).scalar() or 0
    max_id = db.execute(select(func.max(PyrusTask.id))).scalar() or 0
    rows = db.execute(
        text(
            "SELECT name, position, cycles, last_batch_size, last_result, updated_at "
            "FROM sweep_cursors ORDER BY name"
        )
    ).mappings().all()
    out: dict[str, Any] = {"tasks_total": int(total), "max_task_pk": int(max_id),
                           "sweeps": []}
    for r in rows:
        remaining = db.execute(
            select(func.count(PyrusTask.id)).where(PyrusTask.id > int(r["position"]))
        ).scalar() or 0
        out["sweeps"].append(
            {
                "name": r["name"],
                "position": int(r["position"]),
                "full_cycles_done": int(r["cycles"]),
                "tasks_remaining_in_cycle": int(remaining),
                "last_batch_size": int(r["last_batch_size"]),
                "last_result": r["last_result"],
                "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
            }
        )
    return out


def document_storage_reachable(db: Session) -> dict[str, Any]:
    """Виден ли из ЭТОГО процесса сам файл, а не только запись о нём.

    Берётся реальный документ со storage_key и проверяется наличие файла
    на диске. Проверять существование каталога недостаточно: при
    отсутствующем томе каталог создаётся пустым и выглядит нормально.
    """
    from app.core.config import get_settings
    from app.services.documents import storage

    row = db.execute(
        text(
            "SELECT storage_key FROM documents "
            "WHERE storage_key IS NOT NULL "
            "AND download_status IN ('READY','CLEAN') LIMIT 1"
        )
    ).scalar_one_or_none()
    if row is None:
        return {"checked": False, "reason": "нет ни одного скачанного документа"}
    settings = get_settings()
    path = storage.clean_dir(settings) / str(row)
    ok = path.exists()
    return {
        "checked": True,
        "readable": ok,
        "detail": (
            "файлы видны" if ok else
            "запись о файле есть, самого файла процесс не видит — "
            "вероятно не смонтирован том document_storage"
        ),
    }


def pipeline_coverage(db: Session) -> dict[str, Any]:
    """Честная воронка синхронизации: сколько объявлено, где застряло.

    Считается по фактическим статусам, а не по кэшу: цель — чтобы ответ
    «сколько Hub ещё не успел» нельзя было приукрасить.
    """
    from app.services.documents.metrics import get_document_metrics, pending_by_sensitivity

    metrics = get_document_metrics(db)
    by_sensitivity = pending_by_sensitivity(db)

    sources = db.execute(
        text(
            """
            SELECT count(*) FILTER (WHERE ok > 0) AS syncing,
                   count(*) FILTER (WHERE ok = 0) AS blocked
            FROM (SELECT r.source_id, count(*) FILTER (WHERE r.status='SUCCESS') AS ok
                  FROM sync_runs r JOIN pyrus_sources s ON s.id = r.source_id
                  WHERE r.started_at > now() - interval '24 hours'
                    AND s.source_type = 'FORM'
                  GROUP BY 1) t
            """
        )
    ).mappings().one()

    history = db.execute(
        text(
            "SELECT count(DISTINCT task_id) AS tasks_with_history, count(*) AS events "
            "FROM task_audit_events"
        )
    ).mappings().one()

    return {
        "documents": {
            **metrics,
            "pending_by_sensitivity": by_sensitivity,
        },
        "file_versions": {
            "version_chains": metrics["version_chains"],
            "superseding_versions": metrics["superseding_versions"],
        },
        "sources": {
            "syncing_last_24h": int(sources["syncing"] or 0),
            "blocked_by_pyrus_permissions": int(sources["blocked"] or 0),
        },
        "history": {
            "tasks_with_accumulated_history": int(history["tasks_with_history"] or 0),
            "events": int(history["events"] or 0),
        },
        "sweeps": sweep_status(db),
        "document_storage": document_storage_reachable(db),
        "limitations": [
            "Pyrus не отдаёт надёжный общий declared attachments для всей "
            "разрешённой области; coverage_percent считается от discovered.",
            "Формы без доступа у технической учётной записи не синхронизируются "
            "и в показатели не входят вовсе.",
            "Прежнее значение поля Pyrus не отдаёт: до первого снимка оно "
            "остаётся UNKNOWN_PRIOR_VALUE и достроено быть не может.",
        ],
    }

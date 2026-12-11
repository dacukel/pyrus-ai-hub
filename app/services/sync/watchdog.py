"""Этап G3, раздел G3B-5: watchdog для sync без прогресса.

Найдено живым инцидентом (Волна 3, источник 69): обрыв SSH-сессии оставил
execute_run() зависшим (процесс мёртв, но SyncRun.status оставался RUNNING,
а Redis-блокировка держалась до истечения TTL). Ручное восстановление
потребовало вручную определять "завис или просто медленно" через
docker stats. Этот модуль автоматизирует то же самое решение через
last_heartbeat_at, который execute_run() теперь обновляет на каждой
странице (app/services/sync/forms.py).
"""

import dataclasses
import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.enums import SyncStatus
from app.db.models.audit import AuditLog
from app.db.models.sync import SyncRun
from app.services.sync.lock import SyncSourceLock

_DEFAULT_STALL_THRESHOLD = datetime.timedelta(minutes=10)


@dataclasses.dataclass
class StalledRunRecovery:
    run_id: int
    source_id: int
    last_heartbeat_at: datetime.datetime | None
    lock_released: bool


def detect_and_recover_stalled_runs(
    db: Session,
    *,
    threshold: datetime.timedelta = _DEFAULT_STALL_THRESHOLD,
    now: datetime.datetime | None = None,
) -> list[StalledRunRecovery]:
    """Находит RUNNING SyncRun без heartbeat дольше threshold, помечает
    STALLED и снимает связанную Redis-блокировку (тем же CAS-safe release,
    что и штатный SyncSourceLock.__exit__ — безопасно, даже если run на
    самом деле жив и всё ещё держит owner-совпадающий ключ, снятие с
    неверным owner — no-op по Lua-скрипту)."""
    now = now or datetime.datetime.now(tz=datetime.UTC)
    cutoff = now - threshold

    stalled_candidates = db.execute(
        select(SyncRun).where(
            SyncRun.status == SyncStatus.RUNNING,
            SyncRun.last_heartbeat_at.is_not(None),
            SyncRun.last_heartbeat_at < cutoff,
        )
    ).scalars().all()

    recoveries: list[StalledRunRecovery] = []
    for run in stalled_candidates:
        run.status = SyncStatus.STALLED
        lock = SyncSourceLock(run.source_id, owner=str(run.id))
        lock.release()
        db.add(
            AuditLog(
                actor="watchdog",
                action="sync_stalled",
                entity_type="sync_run",
                entity_id=str(run.id),
                details_json={
                    "source_id": run.source_id,
                    "last_heartbeat_at": (
                        run.last_heartbeat_at.isoformat() if run.last_heartbeat_at else None
                    ),
                    "received_count": run.received_count,
                    "created_count": run.created_count,
                },
                created_at=now,
            )
        )
        db.add(
            AuditLog(
                actor="watchdog",
                action="stale_lock_recovered",
                entity_type="sync_run",
                entity_id=str(run.id),
                details_json={"source_id": run.source_id},
                created_at=now,
            )
        )
        recoveries.append(
            StalledRunRecovery(
                run_id=run.id, source_id=run.source_id,
                last_heartbeat_at=run.last_heartbeat_at, lock_released=True,
            )
        )
    db.commit()
    return recoveries

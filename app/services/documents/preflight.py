"""Продолжение Этапа G4, раздел 4: pre-flight перед КАЖДОЙ controlled
download wave. Агрегированный отчёт БЕЗ имён файлов и без содержимого
документов — раздел прямо требует "агрегированный отчёт без PII".

Волна НЕ должна продолжаться, если: свободного места недостаточно, ClamAV
unhealthy, ключ шифрования недоступен, document storage недоступен,
quarantine переполнен, task sync в аварийном состоянии (раздел 4)."""

import dataclasses
import datetime
import shutil

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.enums import SyncStatus
from app.db.models.document import Document
from app.db.models.sync import SyncRun
from app.services.documents import scan, storage
from app.services.documents.crypto import document_encryption_configured

#: Окно, в котором зависший прогон считается признаком ТЕКУЩЕЙ аварии.
#: За его пределами запись остаётся в истории, но конвейер не блокирует.
STALLED_LOOKBACK_HOURS = 6


@dataclasses.dataclass
class PreflightReport:
    ok: bool
    blockers: list[str]
    disk_total_gb: float
    disk_free_gb: float
    disk_min_required_gb: int
    storage_used_gb: float
    storage_quota_gb: int
    quarantine_used_gb: float
    quarantine_quota_gb: int
    clamav_available: bool
    document_encryption_key_configured: bool
    stalled_sync_runs: int
    documents_by_status: dict[str, int]
    documents_by_scan_status: dict[str, int]
    #: Всего STALLED за историю — справочно. Блокирует ТОЛЬКО недавнее
    #: количество (stalled_sync_runs), см. комментарий в run_preflight_check.
    stalled_sync_runs_total: int = 0


def run_preflight_check(db: Session, settings: Settings | None = None) -> PreflightReport:
    settings = settings or get_settings()
    blockers: list[str] = []

    storage.ensure_storage_dirs(settings)
    disk = shutil.disk_usage(storage.quarantine_dir(settings))
    disk_free_gb = disk.free / 1024**3
    disk_total_gb = disk.total / 1024**3
    if disk_free_gb < settings.document_min_free_space_gb:
        blockers.append(
            f"свободного места на диске недостаточно: {disk_free_gb:.1f}GB < "
            f"{settings.document_min_free_space_gb}GB (DOCUMENT_MIN_FREE_SPACE_GB)"
        )

    storage_used_gb = storage.storage_usage_bytes(settings) / 1024**3
    if storage_used_gb >= settings.document_storage_quota_gb:
        blockers.append(
            f"квота хранилища документов исчерпана: {storage_used_gb:.1f}GB >= "
            f"{settings.document_storage_quota_gb}GB"
        )

    quarantine_used_gb = storage.quarantine_usage_bytes(settings) / 1024**3
    if quarantine_used_gb >= settings.document_quarantine_quota_gb:
        blockers.append(
            f"квота карантина исчерпана: {quarantine_used_gb:.1f}GB >= "
            f"{settings.document_quarantine_quota_gb}GB"
        )

    clamav_ok = scan.clamav_available(settings)
    if settings.malware_scan_required and not clamav_ok:
        blockers.append("ClamAV недоступен, а MALWARE_SCAN_REQUIRED=true")

    key_ok = document_encryption_configured(settings)
    if not key_ok:
        blockers.append("document_encryption_key не настроен")

    # GATE E.4C.2: считаются только НЕДАВНИЕ зависшие прогоны.
    #
    # Дефект, найденный живым прогоном: условие считало ВСЕ строки STALLED
    # за всю историю. Записи не удаляются, поэтому счётчик мог только
    # расти — и как только накопилась четвёртая (25, 26, 27 августа и одна
    # свежая), документный конвейер оказался заблокирован НАВСЕГДА:
    # «document_backlog_blocked_by_preflight». Зависший прогон трёхдневной
    # давности ничего не говорит о текущем состоянии sync, а блокировал он
    # так же, как свежий.
    stall_window = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
        hours=STALLED_LOOKBACK_HOURS
    )
    stalled = db.execute(
        select(SyncRun).where(
            SyncRun.status == SyncStatus.STALLED,
            SyncRun.started_at >= stall_window,
        )
    ).scalars().all()
    stalled_total = db.execute(
        select(func.count()).select_from(SyncRun).where(SyncRun.status == SyncStatus.STALLED)
    ).scalar_one()
    if len(stalled) > 3:
        blockers.append(
            f"слишком много STALLED sync runs за последние {STALLED_LOOKBACK_HOURS} ч "
            f"({len(stalled)}) — task sync в аварийном состоянии"
        )

    status_rows = db.execute(select(Document.download_status)).all()
    documents_by_status: dict[str, int] = {}
    for (status_value,) in status_rows:
        key = status_value.value if hasattr(status_value, "value") else str(status_value)
        documents_by_status[key] = documents_by_status.get(key, 0) + 1

    scan_status_rows = db.execute(select(Document.scan_status)).all()
    documents_by_scan_status: dict[str, int] = {}
    for (scan_status_value,) in scan_status_rows:
        key = scan_status_value.value if hasattr(scan_status_value, "value") else str(scan_status_value)
        documents_by_scan_status[key] = documents_by_scan_status.get(key, 0) + 1

    return PreflightReport(
        ok=not blockers,
        blockers=blockers,
        disk_total_gb=round(disk_total_gb, 1),
        disk_free_gb=round(disk_free_gb, 1),
        disk_min_required_gb=settings.document_min_free_space_gb,
        storage_used_gb=round(storage_used_gb, 3),
        storage_quota_gb=settings.document_storage_quota_gb,
        quarantine_used_gb=round(quarantine_used_gb, 3),
        quarantine_quota_gb=settings.document_quarantine_quota_gb,
        clamav_available=clamav_ok,
        document_encryption_key_configured=key_ok,
        stalled_sync_runs=len(stalled),
        stalled_sync_runs_total=stalled_total,
        documents_by_status=documents_by_status,
        documents_by_scan_status=documents_by_scan_status,
    )

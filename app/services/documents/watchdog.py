"""Продолжение Этапа G4, раздел 17/24: watchdog для документов, застрявших
в промежуточных статусах (QUEUED/DOWNLOADING/SCANNING/EXTRACTING) дольше
порога — worker мог упасть/перезапуститься посреди обработки одного файла.
Не трогает QUARANTINED (легитимное долгое ожидание сканирования) и не
удаляет данные — только переводит в FAILED с понятной причиной, чтобы
backlog мог подобрать заново на следующем цикле (download_status
возвращается в обработку только через повторный sync-documents/ручной
пересчёт — на этом этапе намеренно не авто-реставривается в DISCOVERED,
чтобы не зациклиться на вечно падающем файле).

GATE D.2, раздел 4: QUEUED добавлен к отслеживаемым статусам —
claim_discovered_documents (app/services/documents/backlog.py) атомарно
переводит документ DISCOVERED -> QUEUED ДО начала обработки; если worker
убит (deploy --force-recreate, SIGKILL после grace period) в окне между
claim'ом и стартом _run_pipeline, документ навсегда застрял бы в QUEUED —
не виден ни claim_discovered_documents (ищет только DISCOVERED), ни этому
watchdog без этой правки."""

import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.db.enums import DocumentPipelineStatus
from app.db.models.document import Document

logger = get_logger(__name__)

_STALLED_STATUSES = (
    DocumentPipelineStatus.QUEUED,
    DocumentPipelineStatus.DOWNLOADING,
    DocumentPipelineStatus.SCANNING,
    DocumentPipelineStatus.EXTRACTING,
)
_DEFAULT_STALE_THRESHOLD_MINUTES = 30


def detect_and_recover_stalled_documents(
    db: Session, threshold_minutes: int = _DEFAULT_STALE_THRESHOLD_MINUTES
) -> int:
    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=threshold_minutes)
    stalled = db.execute(
        select(Document).where(Document.download_status.in_(_STALLED_STATUSES), Document.updated_at < cutoff)
    ).scalars().all()
    for document in stalled:
        previous_status = document.download_status.value
        document.download_status = DocumentPipelineStatus.FAILED
        document.error = f"Watchdog: застрял в статусе {previous_status} дольше {threshold_minutes} минут"
        logger.warning("document_stalled_recovered", document_id=document.id, previous_status=previous_status)
    if stalled:
        db.commit()
    return len(stalled)

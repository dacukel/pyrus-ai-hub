"""Продолжение Этапа G4, раздел 17/24: watchdog возвращает застрявшие
документы в очередь, не превращая сбой worker в терминальную ошибку файла."""

import datetime
import uuid

from sqlalchemy.orm import Session

from app.db.enums import DocumentPipelineStatus, DocumentSourceType, Sensitivity
from app.db.models.document import Document
from app.services.documents.watchdog import detect_and_recover_stalled_documents


def _make_document(db: Session, status: DocumentPipelineStatus, minutes_ago: int) -> Document:
    document = Document(
        pyrus_file_id=str(uuid.uuid4().int % 900_000_000 + 1_000_000_000),
        filename="test.pdf",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
        download_status=status,
    )
    db.add(document)
    db.flush()
    db.execute(
        Document.__table__.update()
        .where(Document.id == document.id)
        .values(updated_at=datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=minutes_ago))
    )
    db.flush()
    return document


def test_watchdog_requeues_stale_downloading(db_session: Session) -> None:
    document = _make_document(db_session, DocumentPipelineStatus.DOWNLOADING, minutes_ago=60)
    recovered = detect_and_recover_stalled_documents(db_session, threshold_minutes=30)
    assert recovered >= 1
    db_session.refresh(document)
    assert document.download_status == DocumentPipelineStatus.DISCOVERED
    assert document.error is None


def test_watchdog_ignores_recent_downloading(db_session: Session) -> None:
    document = _make_document(db_session, DocumentPipelineStatus.SCANNING, minutes_ago=1)
    detect_and_recover_stalled_documents(db_session, threshold_minutes=30)
    db_session.refresh(document)
    assert document.download_status == DocumentPipelineStatus.SCANNING


def test_watchdog_requeues_stale_queued(db_session: Session) -> None:
    """GATE D.2: claim_discovered_documents переводит DISCOVERED -> QUEUED
    атомарно ДО начала обработки — если worker убит между claim'ом и
    стартом _run_pipeline (напр. deploy --force-recreate), документ иначе
    навсегда застрял бы в QUEUED, не видимый ни повторному claim'у (ищет
    только DISCOVERED), ни этому watchdog'у без явного покрытия QUEUED."""
    document = _make_document(db_session, DocumentPipelineStatus.QUEUED, minutes_ago=60)
    recovered = detect_and_recover_stalled_documents(db_session, threshold_minutes=30)
    assert recovered >= 1
    db_session.refresh(document)
    assert document.download_status == DocumentPipelineStatus.DISCOVERED
    assert document.error is None


def test_watchdog_ignores_quarantined_status(db_session: Session) -> None:
    """QUARANTINED — легитимное долгое ожидание сканирования, не застревание."""
    document = _make_document(db_session, DocumentPipelineStatus.QUARANTINED, minutes_ago=120)
    detect_and_recover_stalled_documents(db_session, threshold_minutes=30)
    db_session.refresh(document)
    assert document.download_status == DocumentPipelineStatus.QUARANTINED

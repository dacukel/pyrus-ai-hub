"""Продолжение Этапа G4, раздел 16/17: backlog-обработка документов по tier —
FIFO, ограничен limit, блокируется pre-flight'ом, пишет DocumentSyncRun."""

import base64
import os
import uuid
from pathlib import Path

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import DocumentPipelineStatus, DocumentSourceType, Sensitivity, SourceType
from app.db.models.document import Document, DocumentSyncRun
from app.db.models.source import PyrusSource
from app.services.documents.backlog import claim_discovered_documents, process_document_backlog_tier

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": AUTH_URL,
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "document_encryption_key": base64.b64encode(os.urandom(32)).decode(),
        "document_storage_dir": str(tmp_path / "documents"),
        "document_min_free_space_gb": 1,
        "malware_scan_required": False,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _make_discovered_document(db: Session, sensitivity: Sensitivity) -> tuple[Document, int]:
    file_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    document = Document(
        pyrus_file_id=str(file_id),
        filename="test.txt",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=sensitivity,
        download_status=DocumentPipelineStatus.DISCOVERED,
    )
    db.add(document)
    db.flush()
    return document, file_id


async def test_backlog_does_not_touch_documents_from_other_tiers(db_session: Session, tmp_path: Path) -> None:
    """БД в тестах общая (SAVEPOINT-изоляция) — с прошлых живых волн там уже
    есть реальные DISCOVERED документы всех чувствительностей, поэтому не
    проверяем, что backlog нашёл именно НАШ синтетический документ (FIFO по
    id может его не захватить при маленьком limit). Проверяем инвариант,
    который держится независимо от объёма реальных данных: обработка tier'а
    "documents-restricted" НЕ трогает документ другой чувствительности."""
    settings = _settings(tmp_path)
    untouched_document, _ = _make_discovered_document(db_session, Sensitivity.RESTRICTED)

    with respx.mock:
        respx.post(AUTH_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
        )
        respx.get(url__regex=r".*/files/download/.*").mock(
            return_value=httpx.Response(200, content=b"plain text content")
        )
        await process_document_backlog_tier(db_session, "documents-confidential", settings, limit=1000)

    db_session.refresh(untouched_document)
    assert untouched_document.download_status == DocumentPipelineStatus.DISCOVERED


async def test_backlog_respects_limit(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    file_ids = []
    for _ in range(3):
        _, file_id = _make_discovered_document(db_session, Sensitivity.RESTRICTED)
        file_ids.append(file_id)

    with respx.mock:
        respx.post(AUTH_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
        )
        for fid in file_ids:
            respx.get(f"{API_URL}/files/download/{fid}").mock(
                return_value=httpx.Response(200, content=b"content")
            )
        result = await process_document_backlog_tier(db_session, "documents-restricted", settings, limit=2)

    assert result["processed"] == 2


async def test_backlog_records_document_sync_run(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _make_discovered_document(db_session, Sensitivity.INTERNAL)

    with respx.mock:
        respx.post(AUTH_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
        )
        respx.get(url__regex=r".*/files/download/.*").mock(
            return_value=httpx.Response(200, content=b"content")
        )
        await process_document_backlog_tier(db_session, "documents-internal", settings, limit=5)

    run = db_session.execute(
        select(DocumentSyncRun).where(DocumentSyncRun.wave_label == "backlog:documents-internal")
    ).scalars().first()
    assert run is not None
    assert run.status == "success"
    assert run.files_discovered >= 1


async def test_backlog_blocked_by_preflight_when_no_encryption_key(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path, document_encryption_key="")
    _make_discovered_document(db_session, Sensitivity.HIGHLY_RESTRICTED)

    result = await process_document_backlog_tier(db_session, "documents-highly-restricted", settings, limit=5)
    assert result == {"processed": 0, "skipped_preflight": 1}


async def test_backlog_unknown_tier_raises(db_session: Session, tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    try:
        await process_document_backlog_tier(db_session, "not-a-real-tier", settings)
        raise AssertionError("должно было поднять ValueError")
    except ValueError:
        pass


def test_claim_marks_documents_queued_so_a_second_claim_does_not_repeat_them(db_session: Session) -> None:
    """GATE D: живой инцидент — ручной backlog-скрипт (process-documents CLI)
    и планировщик Celery (process_document_backlog_tier) оба сканировали
    DISCOVERED без claim'а и могли выбрать один и тот же документ, оба
    пытались создать DocumentVersion(id, 1) -> uq_doc_version UniqueViolation
    (дважды воспроизведено в regression-прогонах на реальных document_id
    во время активного backlog). claim_discovered_documents переводит
    захваченные строки в QUEUED атомарно — повторный claim с тем же
    фильтром больше их не видит."""
    # Свой источник, а не общая очередь: в базе лежат реальные DISCOVERED
    # документы прошлых волн, и после обнаружения исторических версий их
    # стало 5 017 у одной только RESTRICTED. Свежесозданный документ имеет
    # самый большой id и в выборку по общей очереди не попадёт ни при
    # каком порядке — проверялся бы объём очереди, а не сам claim.
    source = _make_source(db_session)
    document, _ = _make_discovered_document(db_session, Sensitivity.RESTRICTED)
    document.source_id = source.id
    db_session.flush()

    first = claim_discovered_documents(db_session, limit=10, source_id=source.id)
    assert document.id in {d.id for d in first}
    db_session.refresh(document)
    assert document.download_status == DocumentPipelineStatus.QUEUED

    second = claim_discovered_documents(db_session, limit=10, source_id=source.id)
    assert document.id not in {d.id for d in second}


def _make_source(db: Session) -> PyrusSource:
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 900_000 + 1000),
        name="Тестовый источник claim",
        source_type=SourceType.FORM,
        enabled=True,
    )
    db.add(source)
    db.flush()
    return source


def test_claim_scopes_by_source_id(db_session: Session) -> None:
    source_a = _make_source(db_session)
    source_b = _make_source(db_session)
    doc_a, _ = _make_discovered_document(db_session, Sensitivity.RESTRICTED)
    doc_b, _ = _make_discovered_document(db_session, Sensitivity.RESTRICTED)
    doc_a.source_id = source_a.id
    doc_b.source_id = source_b.id
    db_session.flush()

    claimed = claim_discovered_documents(db_session, limit=1000, source_id=source_a.id)
    claimed_ids = {d.id for d in claimed}
    assert doc_a.id in claimed_ids
    assert doc_b.id not in claimed_ids


def test_claim_respects_limit(db_session: Session) -> None:
    source = _make_source(db_session)
    for _ in range(3):
        d, _ = _make_discovered_document(db_session, Sensitivity.RESTRICTED)
        d.source_id = source.id
    db_session.flush()

    claimed = claim_discovered_documents(db_session, limit=2, source_id=source.id)
    assert len(claimed) == 2

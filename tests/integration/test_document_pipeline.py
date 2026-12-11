"""Этап G4: end-to-end интеграционный тест полного конвейера документа —
discover -> download(respx-mock) -> quarantine(encrypt) -> scan(РЕАЛЬНЫЙ
ClamAV-контейнер, если доступен) -> extract -> fragment/table/cell -> ready.

Использует реальную БД (db_session с SAVEPOINT) и реальное файловое
хранилище во временном каталоге (tmp_path) — НЕ трогает document_storage_dir
продакшена. Синтетический CSV, никаких реальных документов."""

import asyncio
import base64
import datetime
import os
import uuid

import httpx
import respx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.pyrus import PyrusClient
from app.core.config import Settings
from app.db.enums import (
    DocumentExtractionStatus,
    DocumentPipelineStatus,
    DocumentScanStatus,
    Sensitivity,
    SourceType,
)
from app.db.models.document import (
    Document,
    DocumentCell,
    DocumentFragment,
    DocumentTable,
    DocumentVersion,
)
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.documents import discovery_sync, pipeline
from app.services.documents.pipeline import process_discovered_document

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings(tmp_path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": AUTH_URL,
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "raw_payload_encryption_key": "",
        "store_raw_pyrus_payload": False,
        "document_encryption_key": base64.b64encode(os.urandom(32)).decode(),
        "document_storage_dir": str(tmp_path / "documents"),
        "document_max_size_mb": 10,
        "malware_scan_required": True,
        "ocr_enabled": True,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _make_source_and_task(db: Session) -> tuple[PyrusSource, PyrusTask, int]:
    task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    file_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    source = PyrusSource(
        pyrus_source_id=str(uuid.uuid4().int % 90_000 + 1000),
        name="Тестовый источник документов",
        source_type=SourceType.FORM,
        sensitivity=Sensitivity.INTERNAL,
        chat_visible=False,
        enabled=True,
    )
    db.add(source)
    db.flush()
    now = datetime.datetime.now(datetime.UTC)
    task = PyrusTask(
        pyrus_task_id=task_id,
        form_id=int(source.pyrus_source_id),
        create_date=now,
        last_modified_date=now,
        current_step=1,
        first_seen_at=now,
        last_seen_at=now,
        normalized_payload={
            "id": task_id,
            "fields": [
                {
                    "id": 1,
                    "name": "Смета",
                    "type": "file",
                    "value": {
                        "id": file_id,
                        "name": "smeta.csv",
                        "size": 40,
                        "md5": "deadbeefdeadbeefdeadbeefdeadbeef",
                        "version": 1,
                    },
                }
            ],
            "comments": [],
        },
    )
    db.add(task)
    db.flush()
    db.add(PyrusTaskSource(task_id=task.id, source_id=source.id))
    db.flush()
    return source, task, file_id


@respx.mock
def test_full_pipeline_csv_document_reaches_ready(db_session: Session, tmp_path) -> None:
    settings = _settings(tmp_path)
    source, task, file_id = _make_source_and_task(db_session)
    created = discovery_sync.sync_documents_for_task(db_session, task, source, settings)
    assert created == 1

    document = db_session.execute(
        select(Document).where(Document.pyrus_file_id == str(file_id))
    ).scalar_one()
    assert document.download_status == DocumentPipelineStatus.DISCOVERED

    csv_bytes = "Статья,Сумма\nАренда,1000\nСвязь,200\n".encode()
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    respx.get(f"{API_URL}/files/download/{file_id}").mock(
        return_value=httpx.Response(200, content=csv_bytes)
    )

    async def _run() -> None:
        async with PyrusClient(settings) as client:
            await process_discovered_document(db_session, document=document, client=client, settings=settings)

    asyncio.run(_run())
    db_session.flush()

    assert document.download_status == DocumentPipelineStatus.READY, document.error
    assert document.scan_status == DocumentScanStatus.CLEAN
    # Регрессия: Document.extraction_status — денормализованное поле,
    # отдельное от DocumentExtraction.status — должно синхронизироваться,
    # иначе живая волна G4B-1 показала extraction_status=NOT_STARTED даже
    # для READY-документов с реально выполненным извлечением.
    assert document.extraction_status == DocumentExtractionStatus.DONE
    assert document.sha256 is not None
    assert document.storage_key is not None
    assert document.mime_mismatch is False

    from app.db.models.document import DocumentTableRow, DocumentVersion

    version = db_session.execute(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).scalar_one()
    table = db_session.execute(
        select(DocumentTable).where(DocumentTable.document_version_id == version.id)
    ).scalar_one()
    assert table.row_count == 3
    row_ids = db_session.execute(
        select(DocumentTableRow.id).where(DocumentTableRow.table_id == table.id)
    ).scalars().all()
    cells = db_session.execute(
        select(DocumentCell).where(DocumentCell.row_id.in_(row_ids))
    ).scalars().all()
    assert any(c.raw_value == "Аренда" for c in cells)


@respx.mock
def test_pipeline_sanitizes_nul_from_extracted_text(db_session: Session, tmp_path, monkeypatch) -> None:
    """A parser/OCR NUL must not poison PostgreSQL or abort the backlog batch."""
    settings = _settings(tmp_path)
    source, task, file_id = _make_source_and_task(db_session)
    discovery_sync.sync_documents_for_task(db_session, task, source, settings)
    document = db_session.execute(
        select(Document).where(Document.pyrus_file_id == str(file_id))
    ).scalar_one()
    document.filename = "smeta.txt"
    monkeypatch.setattr(pipeline.magic, "from_buffer", lambda _data, mime=True: "text/plain")

    csv_bytes = b"Name,Value\nsafe\x00text,123\n"
    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    respx.get(f"{API_URL}/files/download/{file_id}").mock(
        return_value=httpx.Response(200, content=csv_bytes)
    )

    async def _run() -> None:
        async with PyrusClient(settings) as client:
            await process_discovered_document(db_session, document=document, client=client, settings=settings)

    asyncio.run(_run())
    db_session.flush()

    assert document.download_status == DocumentPipelineStatus.READY, document.error
    version_id = db_session.execute(
        select(DocumentVersion.id).where(DocumentVersion.document_id == document.id)
    ).scalar_one()
    fragments = db_session.execute(
        select(DocumentFragment).where(DocumentFragment.document_version_id == version_id)
    ).scalars().all()
    assert all("\x00" not in (fragment.text or "") for fragment in fragments)
    assert all("\x00" not in (cell.raw_value or "") for cell in db_session.execute(select(DocumentCell)).scalars())


@respx.mock
def test_pipeline_blocks_suspicious_extension_without_download(db_session: Session, tmp_path) -> None:
    settings = _settings(tmp_path)
    source, task, file_id = _make_source_and_task(db_session)
    discovery_sync.sync_documents_for_task(db_session, task, source, settings)
    document = db_session.execute(
        select(Document).where(Document.pyrus_file_id == str(file_id))
    ).scalar_one()
    document.filename = "invoice.exe"
    db_session.flush()

    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    download_route = respx.get(f"{API_URL}/files/download/{file_id}")

    async def _run() -> None:
        async with PyrusClient(settings) as client:
            await process_discovered_document(db_session, document=document, client=client, settings=settings)

    asyncio.run(_run())

    assert document.download_status == DocumentPipelineStatus.BLOCKED
    assert download_route.call_count == 0


@respx.mock
def test_pipeline_fails_gracefully_for_non_numeric_file_id(db_session: Session, tmp_path) -> None:
    """Раздел G4G продолжения: вложения статей БЗ используют UUID
    pyrus_file_id — конвейер не должен пытаться скачать по непроверенному
    пути, только честный FAILED со внятной причиной."""
    from app.db.enums import DocumentSourceType

    settings = _settings(tmp_path)
    _make_source_and_task(db_session)
    fake_uuid_file_id = str(uuid.uuid4())
    document = Document(
        pyrus_file_id=fake_uuid_file_id,
        filename="справка.pdf",
        source_type=DocumentSourceType.KNOWLEDGE_ARTICLE,
        sensitivity=Sensitivity.INTERNAL,
    )
    db_session.add(document)
    db_session.flush()

    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    download_route = respx.get(f"{API_URL}/files/download/{fake_uuid_file_id}")

    async def _run() -> None:
        async with PyrusClient(settings) as client:
            await process_discovered_document(db_session, document=document, client=client, settings=settings)

    asyncio.run(_run())

    assert document.download_status == DocumentPipelineStatus.FAILED
    assert "не числовой" in document.error
    assert download_route.call_count == 0

"""Продолжение Этапа G4, раздел 20: safe document download — authenticated,
authorized (только admin), audited, decrypt-on-demand в память, без
постоянного публичного URL. Использует общие фикстуры client/authed_client/
test_user из conftest.py (test_user — admin=True по умолчанию)."""

import base64
import hashlib
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.security import hash_password
from app.db.enums import DocumentPipelineStatus, DocumentScanStatus, DocumentSourceType, Sensitivity
from app.db.models.audit import AuditLog
from app.db.models.document import Document
from app.db.models.user import User
from app.main import app
from app.services.documents import storage as document_storage
from app.web.sessions import SESSION_COOKIE_NAME, create_session


@pytest.fixture
def isolated_document_settings(tmp_path: Path):
    """Отдельный document_storage_dir и ключ шифрования — НЕ трогает
    production document_storage volume. model_copy от РЕАЛЬНЫХ settings
    (не Settings() с нуля) — иначе session_secret отличался бы от того,
    которым authed_client подписал cookie, и аутентификация ломалась бы на
    каждом запросе (get_web_user тоже резолвит Depends(get_settings))."""
    settings = get_settings().model_copy(
        update={
            "document_encryption_key": base64.b64encode(os.urandom(32)).decode(),
            "document_storage_dir": str(tmp_path / "documents"),
        }
    )
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        yield settings
    finally:
        del app.dependency_overrides[get_settings]


def _make_ready_document(db: Session, settings: Settings, plaintext: bytes = b"secret document content") -> Document:
    sha256 = hashlib.sha256(plaintext).hexdigest()
    storage_key = document_storage.write_to_quarantine(sha256, plaintext, settings)
    document_storage.promote_to_clean(storage_key, settings)

    document = Document(
        pyrus_file_id=str(uuid.uuid4().int % 900_000_000 + 1_000_000_000),
        filename="secret.txt",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
        download_status=DocumentPipelineStatus.READY,
        scan_status=DocumentScanStatus.CLEAN,
        sha256=sha256,
        storage_key=storage_key,
        mime_type_detected="text/plain",
    )
    db.add(document)
    db.flush()
    return document


def test_admin_can_download_and_gets_original_bytes(
    authed_client: TestClient, db_session: Session, isolated_document_settings: Settings
) -> None:
    plaintext = b"secret document content for admin download test"
    document = _make_ready_document(db_session, isolated_document_settings, plaintext)

    response = authed_client.get(f"/documents/{document.id}/download")
    assert response.status_code == 200
    assert response.content == plaintext
    assert response.headers["cache-control"] == "no-store"
    assert "attachment" in response.headers["content-disposition"]

    accessed_event = db_session.execute(
        select(AuditLog).where(AuditLog.action == "document_accessed", AuditLog.entity_id == str(document.id))
    ).first()
    assert accessed_event is not None


def test_download_rejects_non_ready_document(
    authed_client: TestClient, db_session: Session, isolated_document_settings: Settings
) -> None:
    document = Document(
        pyrus_file_id=str(uuid.uuid4().int % 900_000_000 + 1_000_000_000),
        filename="notready.txt",
        source_type=DocumentSourceType.TASK_FIELD,
        sensitivity=Sensitivity.INTERNAL,
        download_status=DocumentPipelineStatus.DISCOVERED,
    )
    db_session.add(document)
    db_session.flush()

    response = authed_client.get(f"/documents/{document.id}/download")
    assert response.status_code == 409


def test_non_admin_cannot_download(client: TestClient, db_session: Session) -> None:
    non_admin = User(
        username=f"non_admin_{uuid.uuid4().hex[:8]}",
        password_hash=hash_password("Test_Password_123!"),
        is_active=True,
        is_admin=False,
    )
    db_session.add(non_admin)
    db_session.commit()
    db_session.refresh(non_admin)

    raw_token, _ = create_session(db_session, non_admin, get_settings(), ip_address="127.0.0.1", user_agent="pytest")
    client.cookies.set(SESSION_COOKIE_NAME, raw_token)

    # is_admin проверяется ДО загрузки документа из БД — реальный документ
    # не нужен, достаточно любого числового ID.
    fake_document_id = 999_999_999
    response = client.get(f"/documents/{fake_document_id}/download")
    assert response.status_code == 403

    denied_event = db_session.execute(
        select(AuditLog).where(
            AuditLog.action == "document_access_denied", AuditLog.entity_id == str(fake_document_id)
        )
    ).first()
    assert denied_event is not None

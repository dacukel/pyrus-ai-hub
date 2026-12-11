"""Этап G3, раздел G3B-1/15: ретроактивная миграция legacy plaintext-задач
confidential/restricted/highly_restricted источников в safe storage."""

import base64
import datetime
import os
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import Sensitivity, SourceType
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask, PyrusTaskSource, PyrusTaskVersion
from app.services import crypto, sensitive_migration


def _b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "pyrus_auth_url": "https://accounts.pyrus.test/api/v4/auth",
        "pyrus_login": "bot@example.com",
        "pyrus_security_key": "secret",
        "raw_payload_encryption_key": _b64_key(),
        "raw_payload_encryption_key_version": 1,
        "store_raw_pyrus_payload": True,
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _legacy_plaintext_source(db: Session, sensitivity: Sensitivity) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM,
        pyrus_source_id=str(form_id),
        name="Legacy plaintext форма",
        enabled=True,
        sensitivity=sensitivity,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return source


def _legacy_plaintext_task(
    db: Session, source: PyrusSource, secret_value: str, comment_text: str | None
) -> PyrusTask:
    """Имитирует состояние ДО подключения safe storage (G3A) — полный сырой
    payload лежит прямо в normalized_payload, без _storage_mode, без
    encrypted_raw_payload."""
    pyrus_task_id = uuid.uuid4().int % 900_000_000 + 1_000_000_000
    now = datetime.datetime.now(tz=datetime.UTC)
    full_task = {
        "id": pyrus_task_id,
        "form_id": int(source.pyrus_source_id),
        "create_date": "2026-01-01T00:00:00Z",
        "last_modified_date": "2026-01-02T00:00:00Z",
        "is_closed": False,
        "current_step": 1,
        "fields": [{"id": 1, "type": "text", "name": "ИНН", "value": secret_value}],
    }
    task = PyrusTask(
        pyrus_task_id=pyrus_task_id,
        form_id=full_task["form_id"],
        create_date=now,
        last_modified_date=now,
        normalized_payload=full_task,
        encrypted_raw_payload=None,
        content_hash="deadbeef",
        first_seen_at=now,
        last_seen_at=now,
    )
    db.add(task)
    db.flush()
    db.add(PyrusTaskSource(task_id=task.id, source_id=source.id))
    db.add(
        PyrusTaskVersion(
            task_id=task.id,
            last_modified_date=now,
            content_hash="deadbeef",
            normalized_payload=full_task,
            created_at=now,
        )
    )
    if comment_text is not None:
        db.add(
            PyrusComment(
                pyrus_comment_id=1,
                task_id=task.id,
                create_date=now,
                author_ref={},
                event_type="comment",
                text_redacted=comment_text,
                content_hash="c0ffee",
                created_at=now,
            )
        )
    db.commit()
    db.refresh(task)
    return task


def test_migrate_confidential_source_encrypts_and_redacts(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.CONFIDENTIAL)
    secret = "СЕКРЕТНЫЙ_ИНН_7000000001"
    task = _legacy_plaintext_task(db_session, source, secret, comment_text="приватный комментарий")

    settings = _settings()
    result = sensitive_migration.migrate_source_fully(
        db_session, source, batch_size=10, dry_run=False, settings=settings
    )

    assert result.tasks_migrated == 1
    assert result.tasks_already_safe == 0
    assert result.versions_migrated == 1
    assert result.comments_redacted == 1
    assert result.comments_encrypted == 0

    db_session.refresh(task)
    assert task.encrypted_raw_payload is not None
    assert task.normalized_payload["_storage_mode"] == "redacted_safe_storage"
    assert "value" not in task.normalized_payload["fields"][0]

    decrypted = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
    assert decrypted["fields"][0]["value"] == secret

    version = db_session.execute(
        select(PyrusTaskVersion).where(PyrusTaskVersion.task_id == task.id)
    ).scalar_one()
    assert version.normalized_payload["_storage_mode"] == "redacted_safe_storage"

    comment = db_session.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id)
    ).scalar_one()
    assert comment.text_redacted is None
    assert comment.encrypted_text is None  # confidential -> редактируется, не шифруется


def test_migrate_highly_restricted_source_encrypts_comments(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.HIGHLY_RESTRICTED)
    comment_text = "паспорт 4507 123456"
    task = _legacy_plaintext_task(db_session, source, "secret", comment_text=comment_text)

    settings = _settings()
    result = sensitive_migration.migrate_source_fully(
        db_session, source, batch_size=10, dry_run=False, settings=settings
    )
    assert result.comments_encrypted == 1
    assert result.comments_redacted == 0

    comment = db_session.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id)
    ).scalar_one()
    assert comment.text_redacted is None
    assert comment.encrypted_text is not None
    decrypted = crypto.decrypt_payload(comment.encrypted_text, settings)
    assert decrypted["text"] == comment_text


def test_migrate_dry_run_changes_nothing(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.CONFIDENTIAL)
    task = _legacy_plaintext_task(db_session, source, "secret", comment_text="text")

    settings = _settings()
    result = sensitive_migration.migrate_source_fully(
        db_session, source, batch_size=10, dry_run=True, settings=settings
    )
    assert result.tasks_migrated == 1  # посчитано, но не применено

    db_session.refresh(task)
    assert task.encrypted_raw_payload is None
    assert "_storage_mode" not in task.normalized_payload
    assert task.normalized_payload["fields"][0]["value"] == "secret"

    comment = db_session.execute(
        select(PyrusComment).where(PyrusComment.task_id == task.id)
    ).scalar_one()
    assert comment.text_redacted == "text"


def test_migrate_is_idempotent_second_run_skips_already_migrated(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.CONFIDENTIAL)
    _legacy_plaintext_task(db_session, source, "secret", comment_text=None)

    settings = _settings()
    first = sensitive_migration.migrate_source_fully(
        db_session, source, batch_size=10, dry_run=False, settings=settings
    )
    assert first.tasks_migrated == 1

    second = sensitive_migration.migrate_source_fully(
        db_session, source, batch_size=10, dry_run=False, settings=settings
    )
    assert second.tasks_migrated == 0
    assert second.tasks_already_safe == 1


def test_migrate_without_encryption_configured_raises(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.CONFIDENTIAL)
    _legacy_plaintext_task(db_session, source, "secret", comment_text=None)

    unconfigured = _settings(raw_payload_encryption_key="", store_raw_pyrus_payload=False)
    with pytest.raises(crypto.EncryptionKeyError):
        sensitive_migration.migrate_source_fully(
            db_session, source, batch_size=10, dry_run=False, settings=unconfigured
        )


def test_rollback_task_restores_plaintext_from_encrypted(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.CONFIDENTIAL)
    secret = "секрет для отката"
    task = _legacy_plaintext_task(db_session, source, secret, comment_text=None)

    settings = _settings()
    sensitive_migration.migrate_source_fully(
        db_session, source, batch_size=10, dry_run=False, settings=settings
    )
    db_session.refresh(task)
    assert "value" not in task.normalized_payload["fields"][0]

    restored = sensitive_migration.rollback_task(db_session, task, settings)
    assert restored is True
    db_session.refresh(task)
    assert task.normalized_payload["fields"][0]["value"] == secret


def test_internal_source_is_rejected_by_migration(db_session: Session) -> None:
    source = _legacy_plaintext_source(db_session, Sensitivity.INTERNAL)
    settings = _settings()
    with pytest.raises(ValueError, match="не требует safe storage"):
        sensitive_migration.migrate_source_fully(
            db_session, source, batch_size=10, dry_run=False, settings=settings
        )

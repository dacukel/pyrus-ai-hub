"""Этап G3, раздел G3B-1: ретроактивная миграция ранее сохранённых
plaintext-задач confidential/restricted/highly_restricted источников (до
подключения safe storage на G3A) в безопасный режим хранения.

Идемпотентно: задача считается уже мигрированной, если
normalized_payload->>'_storage_mode' == 'redacted_safe_storage' (тот же
маркер, что ставит app/services/sensitive_storage.py при обычном sync).
Это одновременно и checkpoint (курсор по task.id), и resume (повторный
запуск просто пропускает уже мигрированные строки), и dry-run (никаких
изменений, только подсчёт) — без отдельной таблицы статуса миграции.
"""

import dataclasses
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusComment, PyrusTask, PyrusTaskSource, PyrusTaskVersion
from app.services import crypto, sensitive_storage


def is_already_migrated(normalized_payload: dict[str, Any] | None) -> bool:
    if normalized_payload is None:
        return False
    return normalized_payload.get("_storage_mode") == "redacted_safe_storage"


@dataclasses.dataclass
class MigrationBatchResult:
    source_id: int
    tasks_scanned: int = 0
    tasks_migrated: int = 0
    tasks_already_safe: int = 0
    versions_migrated: int = 0
    comments_redacted: int = 0
    comments_encrypted: int = 0
    comments_unchanged: int = 0
    last_task_id: int | None = None

    def add(self, other: "MigrationBatchResult") -> None:
        self.tasks_scanned += other.tasks_scanned
        self.tasks_migrated += other.tasks_migrated
        self.tasks_already_safe += other.tasks_already_safe
        self.versions_migrated += other.versions_migrated
        self.comments_redacted += other.comments_redacted
        self.comments_encrypted += other.comments_encrypted
        self.comments_unchanged += other.comments_unchanged
        if other.last_task_id is not None:
            self.last_task_id = other.last_task_id


def migrate_source_batch(
    db: Session,
    source: PyrusSource,
    *,
    after_task_id: int,
    batch_size: int,
    dry_run: bool,
    settings: Settings,
) -> MigrationBatchResult:
    if not sensitive_storage.requires_safe_storage(source.sensitivity):
        raise ValueError(
            f"Источник id={source.id} ({source.sensitivity.value}) не требует safe storage"
        )
    if not crypto.encryption_configured(settings):
        raise crypto.EncryptionKeyError("Шифрование не настроено — миграция невозможна")

    comment_mode = sensitive_storage.comment_storage_mode(source.sensitivity)

    tasks = db.execute(
        select(PyrusTask)
        .join(PyrusTaskSource, PyrusTaskSource.task_id == PyrusTask.id)
        .where(PyrusTaskSource.source_id == source.id, PyrusTask.id > after_task_id)
        .order_by(PyrusTask.id)
        .limit(batch_size)
    ).scalars().all()

    result = MigrationBatchResult(source_id=source.id, tasks_scanned=len(tasks))

    for task in tasks:
        result.last_task_id = task.id
        if is_already_migrated(task.normalized_payload):
            result.tasks_already_safe += 1
            continue

        full_task = task.normalized_payload or {}
        encrypted_blob = crypto.encrypt_payload(full_task, settings)
        redacted = sensitive_storage.redact_task_for_plaintext_storage(full_task)
        if not dry_run:
            task.encrypted_raw_payload = encrypted_blob
            task.normalized_payload = redacted
        result.tasks_migrated += 1

        versions = db.execute(
            select(PyrusTaskVersion).where(PyrusTaskVersion.task_id == task.id)
        ).scalars().all()
        for version in versions:
            if is_already_migrated(version.normalized_payload):
                continue
            if not dry_run:
                version.normalized_payload = sensitive_storage.redact_task_for_plaintext_storage(
                    version.normalized_payload or {}
                )
            result.versions_migrated += 1

        comments = db.execute(
            select(PyrusComment).where(PyrusComment.task_id == task.id)
        ).scalars().all()
        for comment in comments:
            if comment.text_redacted is None:
                result.comments_unchanged += 1
                continue
            if comment_mode == "redacted":
                if not dry_run:
                    comment.text_redacted = None
                result.comments_redacted += 1
            elif comment_mode == "encrypted":
                if not dry_run:
                    comment.encrypted_text = crypto.encrypt_payload(
                        {"text": comment.text_redacted}, settings
                    )
                    comment.text_redacted = None
                result.comments_encrypted += 1
            else:
                result.comments_unchanged += 1

        if not dry_run:
            db.commit()

    return result


def migrate_source_fully(
    db: Session,
    source: PyrusSource,
    *,
    batch_size: int,
    dry_run: bool,
    settings: Settings,
) -> MigrationBatchResult:
    total = MigrationBatchResult(source_id=source.id)
    after_id = 0
    while True:
        batch = migrate_source_batch(
            db, source, after_task_id=after_id, batch_size=batch_size,
            dry_run=dry_run, settings=settings,
        )
        total.add(batch)
        if batch.tasks_scanned == 0 or batch.last_task_id is None:
            break
        after_id = batch.last_task_id
        if batch.tasks_scanned < batch_size:
            break
    return total


def rollback_task(db: Session, task: PyrusTask, settings: Settings) -> bool:
    """Аварийный откат ОДНОЙ задачи: восстанавливает normalized_payload из
    encrypted_raw_payload. Версии/комментарии не восстанавливаются (их
    исходное содержимое намеренно не сохраняется отдельно — см. модуль docstring
    и docs/ENCRYPTION_KEY_RECOVERY.md)."""
    if task.encrypted_raw_payload is None:
        return False
    decrypted = crypto.decrypt_payload(task.encrypted_raw_payload, settings)
    task.normalized_payload = decrypted
    db.commit()
    return True

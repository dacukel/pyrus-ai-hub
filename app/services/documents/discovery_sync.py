"""Этап G4, раздел G4A/6: превращает уже посчитанную metadata-инвентаризацию
(inventory.py) в строки `documents`/`document_sources`. По-прежнему НЕ
скачивает содержимое и не делает новых обращений к Pyrus API — источник
данных тот же normalized_payload/encrypted_raw_payload, что уже
синхронизирован.

Дедупликация по pyrus_file_id (UniqueConstraint на Document.pyrus_file_id,
раздел 10): один и тот же файл, встреченный в нескольких задачах, получает
ОДНУ строку Document и несколько строк DocumentSource — задача-владелец не
теряется ни для одной из ссылок."""

import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.enums import DocumentSourceType
from app.db.models.document import Document, DocumentSource
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask
from app.services import crypto as payload_crypto
from app.services.documents.access_classification import classify_document_access_policy
from app.services.documents.inventory import (
    declared_mime_from_filename,
    discover_files_in_task_payload,
)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _full_task_payload(task: PyrusTask, settings: Settings) -> dict:
    if task.encrypted_raw_payload is not None:
        return payload_crypto.decrypt_payload(task.encrypted_raw_payload, settings)
    return task.normalized_payload or {}


def sync_documents_for_task(
    db: Session, task: PyrusTask, source: PyrusSource, settings: Settings | None = None
) -> int:
    """Возвращает число НОВЫХ строк Document, созданных для этой задачи."""
    settings = settings or get_settings()
    full_task = _full_task_payload(task, settings)
    discovered = discover_files_in_task_payload(full_task)

    created = 0
    for item in discovered:
        document = db.execute(
            select(Document).where(Document.pyrus_file_id == str(item.pyrus_file_id))
        ).scalar_one_or_none()
        source_type = (
            DocumentSourceType.TASK_COMMENT
            if item.location == "comment"
            else DocumentSourceType.TASK_FIELD
        )
        if document is None:
            declared_mime = declared_mime_from_filename(item.filename)
            document = Document(
                pyrus_file_id=str(item.pyrus_file_id),
                filename=item.filename,
                mime_type_declared=declared_mime,
                size_bytes=item.size_bytes,
                pyrus_md5=item.md5,
                source_type=source_type,
                source_id=source.id,
                task_id=task.id,
                comment_id=item.comment_id,
                field_id=item.field_id,
                root_file_id=item.root_id,
                pyrus_version=item.pyrus_version,
                sensitivity=source.sensitivity,
                # GATE D, раздел 4: назначается детерминированно при создании,
                # не оставляется NULL в ожидании несуществующего Web UI (см.
                # app/services/documents/access_classification.py).
                access_policy=classify_document_access_policy(item.filename, declared_mime),
            )
            db.add(document)
            db.flush()
            created += 1
        else:
            # Строка версии неизменяема по содержанию, но связь цепочки
            # могла быть неизвестна на момент её создания: root_id виден
            # только у той версии, которая заменила предыдущую. Дописываем,
            # не трогая остального.
            if document.root_file_id is None and item.root_id is not None:
                document.root_file_id = item.root_id
            if document.pyrus_version is None and item.pyrus_version is not None:
                document.pyrus_version = item.pyrus_version

        already_linked = db.execute(
            select(DocumentSource).where(
                DocumentSource.document_id == document.id,
                DocumentSource.task_id == task.id,
                DocumentSource.comment_id == item.comment_id,
                DocumentSource.field_id == item.field_id,
            )
        ).scalar_one_or_none()
        if already_linked is None:
            db.add(
                DocumentSource(
                    document_id=document.id,
                    source_type=source_type,
                    source_id=source.id,
                    task_id=task.id,
                    comment_id=item.comment_id,
                    field_id=item.field_id,
                    discovered_at=_now(),
                )
            )
    db.flush()
    return created
